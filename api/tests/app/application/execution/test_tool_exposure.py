"""P3-06: exposure plan, lexical ``tool_search`` and the exposure command."""

from __future__ import annotations

import logging

import pytest

from app.application.execution.tool_exposure import (
    ExposurePlan,
    estimate_schema_tokens,
    plan_exposure,
    search_tools,
)
from app.domain.execution.serialization import canonical_json_bytes
from app.domain.models.tool_policy import (
    CONSERVATIVE_TOOL_POLICY,
    ExposureTier,
    ToolDescriptor,
)
from app.domain.services.tools.capability_policy import READ_SAFE, effective_exposure_tier
from app.domain.services.tools.tool_search_tool import TOOL_SEARCH_PACK, ToolSearchTool


def _schema(name: str, description: str, params: tuple[str, ...] = ()) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {param: {"type": "string"} for param in params},
                "required": [],
            },
        },
    }


def _descriptor(name, description, *, pack, policy=READ_SAFE, params=()):
    return ToolDescriptor(
        name=name,
        schema=_schema(name, description, params),
        method=lambda **_: None,
        tool_pack=pack,
        policy=policy,
    )


_CORE_NAMES = (
    "ask_user",
    "context_read_source",
    "read_file",
    "find_files",
    "shell_execute",
    "browser_view",
    "search_web",
)


def descriptors(*, core: int, mcp: int, searchable: bool = True) -> list[ToolDescriptor]:
    """``core`` platform tools (tool_search first when searchable) + ``mcp`` MCP tools."""
    values: list[ToolDescriptor] = []
    if searchable:
        values.append(
            _descriptor(
                "tool_search", "Search deferred tools", pack=TOOL_SEARCH_PACK, params=("query",)
            )
        )
    values.extend(
        _descriptor(name, f"platform {name}", pack="platform")
        for name in _CORE_NAMES[: core - len(values)]
    )
    for index in range(mcp):
        if index == 0:
            values.append(
                _descriptor(
                    "mcp__mail__send_email",
                    "发送邮件给收件人",
                    pack="mcp",
                    policy=CONSERVATIVE_TOOL_POLICY,
                    params=("to", "subject", "body"),
                )
            )
            continue
        values.append(
            _descriptor(
                f"mcp__svc{index:02d}__op",
                f"Operation number {index} of service {index}",
                pack="mcp",
                policy=CONSERVATIVE_TOOL_POLICY,
                params=("target",),
            )
        )
    return values


def test_p3_a12_thirty_mcp_plus_eight_core_exposes_core_only_then_hit_next_round():
    catalog = descriptors(core=8, mcp=30)
    plan = plan_exposure(catalog, exposed_hits=(), budget_tokens=8192, threshold=12)
    assert len(plan.core) == 8
    assert plan.deferred_hit == ()
    assert plan.reason == "threshold"
    assert "tool_search" in plan.core
    # The deferred catalog lists every deferred tool not yet hit (by name).
    assert [name for name, _ in plan.deferred_catalog] == sorted(
        d.name for d in catalog if d.tool_pack == "mcp"
    )
    hits = search_tools(catalog, "发邮件", limit=8)
    assert hits[0] == "mcp__mail__send_email"
    hit_plan = plan_exposure(catalog, exposed_hits=hits, budget_tokens=8192, threshold=12)
    assert hit_plan.deferred_hit == hits
    assert hit_plan.reason == "threshold"
    assert "mcp__mail__send_email" not in dict(hit_plan.deferred_catalog)
    assert hit_plan.exposed == frozenset(plan.core) | frozenset(hits)


def test_p3_tool_search_deterministic_and_bounded():
    d = descriptors(core=8, mcp=30)
    long = search_tools(d, "x" * 10_000, limit=8)
    assert long == () or len(long) <= 8
    assert search_tools(d, "   ", limit=99) == ()
    assert search_tools(d, "", limit=8) == ()
    assert search_tools(d, "发邮件", limit=99) == search_tools(d, "发邮件", limit=8)
    # limit is clamped to 1..8 and ties sort by name.
    many = search_tools(d, "operation service", limit=99)
    assert len(many) == 8
    assert list(many) == sorted(many)
    assert search_tools(d, "operation", limit=0) == many[:1]
    # Parameter names are searchable; core tools are never search hits.
    assert search_tools(d, "subject", limit=8) == ("mcp__mail__send_email",)
    assert search_tools(d, "platform", limit=8) == ()
    assert search_tools(list(reversed(d)), "operation 7", limit=8) == search_tools(
        d, "operation 7", limit=8
    )


def test_p3_small_catalog_full_exposure_zero_cost():
    catalog = descriptors(core=5, mcp=3)
    plan = plan_exposure(catalog, exposed_hits=(), budget_tokens=8192, threshold=12)
    assert plan.reason == "full"
    assert plan.deferred_hit == ()
    assert plan.deferred_catalog == ()
    # Everything but the search tool itself is exposed: no tool_search cost.
    assert set(plan.core) == {d.name for d in catalog} - {"tool_search"}


def test_p3_budget_overflow_tiers_even_below_threshold():
    catalog = descriptors(core=5, mcp=3)
    budget = estimate_schema_tokens([d.schema for d in catalog]) - 1
    plan = plan_exposure(catalog, exposed_hits=(), budget_tokens=budget, threshold=12)
    assert plan.reason == "budget"
    assert plan.deferred_hit == ()
    # tool_search is model-visible only while tiering is active.
    assert "tool_search" in plan.core


def test_p3_without_a_search_tool_everything_stays_exposed():
    catalog = descriptors(core=7, mcp=30, searchable=False)
    plan = plan_exposure(catalog, exposed_hits=(), budget_tokens=8192, threshold=12)
    assert plan.reason == "full"
    assert set(plan.core) == {d.name for d in catalog}


def test_p3_unknown_hits_are_ignored():
    catalog = descriptors(core=8, mcp=30)
    plan = plan_exposure(
        catalog,
        exposed_hits=("mcp__gone__tool", "read_file", "mcp__svc03__op"),
        budget_tokens=8192,
        threshold=12,
    )
    assert plan.deferred_hit == ("mcp__svc03__op",)


def test_p3_estimate_is_utf8_bytes_div4():
    schemas = [d.schema for d in descriptors(core=2, mcp=2)]
    size = len(canonical_json_bytes(schemas))
    assert estimate_schema_tokens(schemas) == (size + 3) // 4
    assert estimate_schema_tokens([]) == 1  # "[]" is two bytes


def test_p3_effective_tier_platform_default_and_integration_override():
    assert effective_exposure_tier("graph_search", tool_pack="kb", policy=READ_SAFE) == (
        ExposureTier.DEFERRED
    )
    assert effective_exposure_tier("read_file", tool_pack="file", policy=READ_SAFE) == (
        ExposureTier.CORE
    )
    assert effective_exposure_tier("tool_search", tool_pack=TOOL_SEARCH_PACK, policy=READ_SAFE) == (
        ExposureTier.CORE
    )
    assert effective_exposure_tier(
        "mcp__x__y", tool_pack="mcp", policy=CONSERVATIVE_TOOL_POLICY
    ) == (ExposureTier.DEFERRED)
    # An integration record may pin an MCP tool to core; the override survives
    # a storage round trip while undeclared policies keep the pre-phase-3 wire.
    pinned = CONSERVATIVE_TOOL_POLICY.model_copy(update={"exposure_tier": ExposureTier.CORE})
    stored = type(pinned).model_validate(pinned.model_dump(mode="json"))
    assert stored.model_dump(mode="json")["exposure_tier"] == "core"
    assert "exposure_tier" not in CONSERVATIVE_TOOL_POLICY.model_dump(mode="json")
    assert effective_exposure_tier("mcp__x__y", tool_pack="mcp", policy=stored) == (
        ExposureTier.CORE
    )


@pytest.mark.asyncio
async def test_p3_tool_search_tool_returns_schemas_and_kernel_state():
    catalog = descriptors(core=8, mcp=30)
    by_name = {d.name: d.schema for d in catalog}
    seen = []

    def search(query, limit):
        seen.append((query, limit))
        return [by_name[name] for name in search_tools(catalog, query, limit=limit)]

    tool = ToolSearchTool(search)
    descriptor = tool.get_tool_descriptor("tool_search")
    assert descriptor.tool_pack == TOOL_SEARCH_PACK
    assert descriptor.policy == READ_SAFE
    assert descriptor.policy.requires_approval() is False
    result = await tool.invoke("tool_search", query="发邮件")
    assert seen == [("发邮件", 8)]
    assert result.success is True
    assert result.data["tools"][0] == by_name["mcp__mail__send_email"]
    assert tool.kernel_state("tool_search", result) == {
        "exposed_deferred_tools": [s["function"]["name"] for s in result.data["tools"]]
    }
    empty = await tool.invoke("tool_search", query="   ", limit=3)
    assert empty.data == {"tools": []}
    assert tool.kernel_state("tool_search", empty) is None


def test_p3_plan_is_frozen_dataclass():
    plan = ExposurePlan(core=("a",), deferred_hit=(), deferred_catalog=(), reason="full")
    with pytest.raises(AttributeError):
        plan.reason = "budget"  # type: ignore[misc]


@pytest.mark.asyncio
async def test_p3_a13_whole_catalog_fingerprint_drift_only_warns_for_approved_invocation(
    caplog, monkeypatch
):
    from app.application.execution.agent_tool_catalog import _BuiltCatalog
    from app.domain.models.tool_result import ToolResult
    from app.domain.services.tools.base import BaseTool, tool
    from tests.app.application.execution.test_agent_tool_catalog import CONTEXT, _bound, _catalog

    class _Pack(BaseTool):
        name = "a13"

        @tool(name="a13_read", description="read", parameters={}, required=[], policy=READ_SAFE)
        async def a13_read(self):
            return ToolResult(success=True, data={"ok": True})

    catalog, _, _ = _catalog(None)
    fingerprints = iter(("fp-at-decision", "fp-at-execution", "fp-at-execution"))

    async def fake_build(payload, context):
        return _BuiltCatalog(packs=[_Pack()], retrieval=[], fingerprint=next(fingerprints))

    monkeypatch.setattr(catalog, "_build", fake_build)
    bound = await _bound(catalog, {}, CONTEXT, "a13_read", {})
    with caplog.at_level(logging.WARNING, logger="app.application.execution.agent_tool_catalog"):
        result = await catalog.invoke(
            {},
            CONTEXT,
            name="a13_read",
            arguments={},
            expected_fingerprint="fp-at-decision",
            **bound,
        )
    # The frozen Invocation contract decides; whole-catalog drift only warns.
    assert result["success"] is True
    assert any("tool catalog drifted" in record.message for record in caplog.records)


# --- RecordToolExposure / ToolExposureChanged -------------------------------


def _exposure(state, names, round_index=0):
    from app.application.execution.decisions.base import command

    return command(state, "RecordToolExposure", {"round_index": round_index, "tool_names": names})


def test_p3_record_tool_exposure_merges_sorted_unique():
    from tests.app.application.execution.test_agent_v3_decisions import _apply, _run_to_model
    from tests.app.application.execution.test_agent_v3_decisions import _state as v3_state

    state, _ = _run_to_model(v3_state(), {})
    state = _apply(state, _exposure(state, ["mcp__b", "mcp__a", "mcp__b"]))
    assert state.exposed_deferred_tools == ("mcp__a", "mcp__b")
    before = state.stream_version
    # Only new names produce an event; a repeat is idempotent.
    state = _apply(state, _exposure(state, ["mcp__a"], round_index=1))
    assert state.stream_version == before
    state = _apply(state, _exposure(state, ["mcp__c", "mcp__a"], round_index=1))
    assert state.exposed_deferred_tools == ("mcp__a", "mcp__b", "mcp__c")


def test_p3_tool_exposure_changed_event_payload():
    from app.domain.execution.commands import CommandEnvelope
    from app.domain.execution.run import RunAggregate
    from tests.app.application.execution.test_agent_v3_decisions import NOW, _run_to_model
    from tests.app.application.execution.test_agent_v3_decisions import _state as v3_state

    state, _ = _run_to_model(v3_state(), {})
    state = state.model_copy(update={"exposed_deferred_tools": ("mcp__a",)})
    registered = _exposure(state, ["mcp__b", "mcp__a"], round_index=2)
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
    assert event.event_type == "ToolExposureChanged"
    assert event.public_payload == {
        "round_index": 2,
        "tool_names": ["mcp__b"],
        "exposed_total": 2,
    }


@pytest.mark.parametrize(
    "names",
    [[], [""], ["x" * 256], [f"t{i}" for i in range(129)]],
)
def test_p3_record_tool_exposure_rejects_invalid_payloads(names):
    from pydantic import ValidationError

    from app.domain.execution.run import RecordToolExposurePayload

    with pytest.raises(ValidationError):
        RecordToolExposurePayload.model_validate({"round_index": 0, "tool_names": names})


# --- v3 planner -------------------------------------------------------------


def test_p3_planner_records_search_hits_before_next_context_prepare():
    from tests.app.application.execution.test_agent_v3_decisions import (
        _apply,
        _declared,
        _next,
        _settle,
        _tool_id,
        ro,
    )

    state, outcomes, _ = _declared([ro("search"), ro("other")])
    search_id = _tool_id(state, 0, 0, "search")
    state = _settle(
        state,
        search_id,
        outcomes,
        {"kernel_state": {"exposed_deferred_tools": ["mcp__mail__send_email", "mcp__b"]}},
    )
    # A round still in flight records nothing.
    assert _next(state, outcomes) is None
    state = _settle(state, _tool_id(state, 0, 1, "other"), outcomes)
    exposure = _next(state, outcomes)
    assert exposure.command_type == "RecordToolExposure"
    assert exposure.command_schema_version == 1
    assert exposure.payload == {
        "round_index": 0,
        "tool_names": ["mcp__b", "mcp__mail__send_email"],
    }
    state = _apply(state, exposure)
    assert state.exposed_deferred_tools == ("mcp__b", "mcp__mail__send_email")
    following = _next(state, outcomes)
    assert following.payload["activity_type"] == "context.prepare"
    assert following.payload["input_payload"]["round"] == 1


def test_p3_planner_skips_names_already_exposed_and_malformed_state():
    from tests.app.application.execution.test_agent_v3_decisions import (
        _declared,
        _next,
        _settle,
        _tool_id,
        ro,
    )

    state, outcomes, _ = _declared([ro("a"), ro("b")])
    state = state.model_copy(update={"exposed_deferred_tools": ("mcp__a",)})
    state = _settle(
        state,
        _tool_id(state, 0, 0, "a"),
        outcomes,
        {"kernel_state": {"exposed_deferred_tools": ["mcp__a"]}},
    )
    state = _settle(
        state,
        _tool_id(state, 0, 1, "b"),
        outcomes,
        {"kernel_state": {"exposed_deferred_tools": [7, ""]}},
    )
    following = _next(state, outcomes)
    assert following.payload["activity_type"] == "context.prepare"


def test_p3_run_context_carries_exposed_deferred_tools():
    from app.application.execution.run_context import run_execution_context
    from tests.app.application.execution.test_agent_v3_decisions import _state as v3_state

    state = v3_state().model_copy(update={"exposed_deferred_tools": ("mcp__a",)})
    assert run_execution_context(state).exposed_deferred_tools == ("mcp__a",)


def test_p3_policy_context_reports_the_effective_tier():
    from app.application.execution.policy_evaluation import PolicyEvaluationService
    from app.domain.services.policy.baseline import baseline_request
    from tests.app.application.execution.test_policy_evaluation import (
        _context,
        _contract,
        _Revisions,
    )

    service = PolicyEvaluationService(cedar_revisions=_Revisions())
    context = _context(None, tiers="template")

    def tier(name, policy, pack):
        return service.tool_request(
            subject=None,  # type: ignore[arg-type]
            contract=_contract(name, policy, pack=pack),
            arguments={},
            context=context,
        ).action.exposure_tier

    assert tier("graph_search", READ_SAFE, "knowledge_base") == "deferred"
    assert tier("read_file", READ_SAFE, "file") == "core"
    assert tier("mcp_collector_read", CONSERVATIVE_TOOL_POLICY, "mcp") == "deferred"
    assert (
        baseline_request(
            CONSERVATIVE_TOOL_POLICY, name="mcp_x", pack="mcp", scope_type="team"
        ).action.exposure_tier
        == "deferred"
    )


def test_p3_exposure_is_read_from_the_newest_round_only():
    """Ruling M4: an earlier round's kernel state is never re-read once a later
    round was declared (it was recorded before that round started)."""
    from tests.app.application.execution.test_agent_v3_decisions import (
        _apply,
        _declared,
        _next,
        _run_to_model,
        _settle,
        _tool_id,
        ro,
    )

    state, outcomes, _ = _declared([ro("search")])
    state = _settle(
        state,
        _tool_id(state, 0, 0, "search"),
        outcomes,
        {"kernel_state": {"exposed_deferred_tools": ["mcp__a"]}},
    )
    state = _apply(state, _next(state, outcomes))
    assert state.exposed_deferred_tools == ("mcp__a",)
    state, model_request = _run_to_model(state, outcomes, round_index=1)
    state = _apply(state, model_request)
    from uuid import UUID

    state = _settle(
        state, UUID(model_request.payload["activity_id"]), outcomes, {"tool_calls": [ro("next")]}
    )
    state = _apply(state, _next(state, outcomes))
    assert max(item.round_index for item in state.rounds) == 1
    # Forget round 0's recording: round 1 is in flight, so nothing is re-read.
    forgotten = state.model_copy(update={"exposed_deferred_tools": ()})
    assert _next(forgotten, outcomes) is None
