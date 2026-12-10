"""P3-06: ``kernel_state`` effect, per-tool exposure tiers and activity routing."""

from __future__ import annotations

import importlib
import inspect
import pkgutil

import pytest

from app.application.execution import activity_types
from app.application.execution.round_scheduler import SERIAL_GROUPS
from app.application.execution.tool_catalog import policy_definition_fields
from app.domain.models.tool_policy import (
    CHILD_RUN_START_ACTIVITY,
    TOOL_CALL_ACTIVITY,
    ApprovalMode,
    ExposureTier,
    ToolCapability,
    ToolEffect,
    ToolExecutionPolicy,
    ToolIdempotency,
)
from app.domain.services.tools import capability_policy
from app.domain.services.tools.base import BaseTool, tool
from app.domain.services.tools.capability_policy import (
    CODE_EXECUTE_INTERACTIVE,
    DELEGATION_INTERACTIVE,
    PLAN_KERNEL_STATE,
    PLATFORM_EXPOSURE_TIERS,
    READ_SAFE,
    SHELL_INTERACTIVE,
    SKILL_LOAD_READ,
    WORKSPACE_WRITE,
    platform_exposure_tier,
)


def test_p3_kernel_state_is_approval_free_like_read_only() -> None:
    assert ToolEffect.KERNEL_STATE.value == "kernel_state"
    assert PLAN_KERNEL_STATE.requires_approval() is False
    assert PLAN_KERNEL_STATE.effect is ToolEffect.KERNEL_STATE
    assert PLAN_KERNEL_STATE.capability is ToolCapability.UNKNOWN
    assert PLAN_KERNEL_STATE.idempotency is ToolIdempotency.SAFE
    assert PLAN_KERNEL_STATE.concurrency_group == "plan"
    gated = PLAN_KERNEL_STATE.model_copy(update={"approval": ApprovalMode.POLICY})
    assert gated.requires_approval() is True
    # Every other non-read effect still needs approval even with approval=never.
    for effect in ToolEffect:
        policy = READ_SAFE.model_copy(update={"effect": effect})
        expected = effect not in {ToolEffect.READ_ONLY, ToolEffect.KERNEL_STATE}
        assert policy.requires_approval() is expected, effect


def test_p3_policy_defaults_core_tier_and_tool_call_activity() -> None:
    assert ExposureTier.CORE.value == "core"
    assert ExposureTier.DEFERRED.value == "deferred"
    assert READ_SAFE.exposure_tier is ExposureTier.CORE
    assert READ_SAFE.activity_type == TOOL_CALL_ACTIVITY
    # The domain cannot import the application activity-type module; the two
    # identifiers must stay equal to the single-source constants.
    assert TOOL_CALL_ACTIVITY == activity_types.TOOL_CALL
    assert CHILD_RUN_START_ACTIVITY == activity_types.CHILD_RUN_START


def test_p3_delegate_policy_routes_child_run_start() -> None:
    assert DELEGATION_INTERACTIVE.activity_type == activity_types.CHILD_RUN_START
    assert DELEGATION_INTERACTIVE.capability is ToolCapability.EXECUTION
    assert DELEGATION_INTERACTIVE.effect is ToolEffect.INTERACTIVE
    assert DELEGATION_INTERACTIVE.idempotency is ToolIdempotency.IDEMPOTENT_WITH_KEY
    assert DELEGATION_INTERACTIVE.approval is ApprovalMode.POLICY
    assert DELEGATION_INTERACTIVE.concurrency_group == "none"
    assert DELEGATION_INTERACTIVE.requires_approval() is True
    fields = policy_definition_fields(DELEGATION_INTERACTIVE)
    assert fields["activity_type"] == activity_types.CHILD_RUN_START
    assert fields["effect"] == "interactive"


def test_p3_other_phase3_presets() -> None:
    expected_skill = READ_SAFE.model_copy(update={"capability": ToolCapability.UNKNOWN})
    assert expected_skill == SKILL_LOAD_READ
    assert SKILL_LOAD_READ.requires_approval() is False
    expected_code = SHELL_INTERACTIVE.model_copy(update={"capability": ToolCapability.EXECUTION})
    assert expected_code == CODE_EXECUTE_INTERACTIVE
    assert CODE_EXECUTE_INTERACTIVE.concurrency_group == "shell"


def _registered_platform_tools() -> dict[str, str]:
    """Every tool name a platform pack registers, mapped to its pack (live registry)."""
    import app.domain.services.tools as tools_package
    from app.application.execution.context_read_tool import ContextReadTool

    for module in pkgutil.iter_modules(tools_package.__path__):
        importlib.import_module(f"{tools_package.__name__}.{module.name}")

    def subclasses(cls):
        for sub in cls.__subclasses__():
            yield sub
            yield from subclasses(sub)

    names: dict[str, str] = {}
    # Production packs only: test modules define their own BaseTool doubles.
    production = {cls for cls in subclasses(BaseTool) if cls.__module__.startswith("app.")}
    for cls in production | {ContextReadTool}:
        for _, member in inspect.getmembers(cls, inspect.isfunction):
            if hasattr(member, "_tool_name"):
                names[member._tool_name] = cls.name
    return names


# Spec name -> real platform tool names (P3-06 core set). Spec tools with no
# current implementation (plan.*, tool.search, agent.delegate, code.execute)
# are absent until the task that registers them.
_SPEC_CORE = {
    "ask_user": {"ask_user"},
    "context.read_source": {"context_read_source"},
    "kb_search": {"kb_search"},
    "file.read": {"read_file"},
    "file.list": {"find_files"},
    "skill.load": {"skill_load"},
}
_SPEC_DEFERRED = {
    "graph_search": {"graph_search"},
    "get_document": {"get_document"},
    "image_generation": {"generate_image"},
    "vision": {"analyze_image", "inspect_image_region"},
    "memory_save": {"memory_save"},
}


def test_p3_platform_tiers_match_spec() -> None:
    registry = _registered_platform_tools()
    tiers = PLATFORM_EXPOSURE_TIERS
    for names in _SPEC_CORE.values():
        assert all(tiers[name] is ExposureTier.CORE for name in names), names
    for names in _SPEC_DEFERRED.values():
        assert all(tiers[name] is ExposureTier.DEFERRED for name in names), names
    for pack in ("shell", "browser"):
        members = {name for name, owner in registry.items() if owner == pack}
        assert members
        assert all(tiers[name] is ExposureTier.CORE for name in members), pack
    with pytest.raises(TypeError):
        tiers["kb_search"] = ExposureTier.DEFERRED  # type: ignore[index]


def test_p3_every_platform_tool_has_an_explicit_tier() -> None:
    registry = _registered_platform_tools()
    platform = {name for name, pack in registry.items() if pack not in {"mcp", "a2a"}}
    # No silent default for platform tools, and no entry naming a missing tool.
    assert platform == set(PLATFORM_EXPOSURE_TIERS)
    for name in platform:
        assert (
            platform_exposure_tier(name, tool_pack=registry[name]) is PLATFORM_EXPOSURE_TIERS[name]
        )
    # MCP/A2A tools default to deferred (integration records may override).
    assert platform_exposure_tier("mcp__mail__send", tool_pack="mcp") is ExposureTier.DEFERRED
    assert platform_exposure_tier("call_remote_agent", tool_pack="a2a") is ExposureTier.DEFERRED


def test_p3_tool_decorator_passes_tier_and_activity_type_through() -> None:
    class _Pack(BaseTool):
        name = "p3_pack"

        @tool(
            name="deferred_read",
            description="d",
            parameters={},
            required=[],
            policy=READ_SAFE,
            exposure_tier=ExposureTier.DEFERRED,
        )
        async def deferred_read(self):
            return {"success": True}

        @tool(
            name="delegate",
            description="d",
            parameters={},
            required=[],
            policy=DELEGATION_INTERACTIVE,
        )
        async def delegate(self):
            return {"success": True}

    pack = _Pack()
    deferred = pack.get_tool_descriptor("deferred_read").policy
    assert deferred.exposure_tier is ExposureTier.DEFERRED
    assert deferred.model_copy(update={"exposure_tier": ExposureTier.CORE}) == READ_SAFE
    # The shared preset itself is never mutated by a per-tool override.
    assert READ_SAFE.exposure_tier is ExposureTier.CORE
    delegate = pack.get_tool_descriptor("delegate").policy
    assert delegate.activity_type == activity_types.CHILD_RUN_START


def test_p3_definition_fields_from_policy() -> None:
    assert policy_definition_fields(PLAN_KERNEL_STATE) == {
        "activity_type": activity_types.TOOL_CALL,
        "exposure_tier": "core",
        "concurrency_group": "plan",
        "effect": "kernel_state",
    }
    deferred = READ_SAFE.model_copy(update={"exposure_tier": ExposureTier.DEFERRED})
    assert policy_definition_fields(deferred)["exposure_tier"] == "deferred"


def _all_presets() -> list[ToolExecutionPolicy]:
    return [
        value
        for value in vars(capability_policy).values()
        if isinstance(value, ToolExecutionPolicy)
    ]


def test_p3_workspace_write_tools_always_get_a_serial_group() -> None:
    # Spec §4.2: workspace_write calls in one round run serially; the round
    # scheduler only serialises SERIAL_GROUPS, so every workspace_write
    # definition must land in one — including integration-declared policies.
    assert WORKSPACE_WRITE.concurrency_group in SERIAL_GROUPS
    for preset in _all_presets():
        if preset.effect is ToolEffect.WORKSPACE_WRITE:
            assert policy_definition_fields(preset)["concurrency_group"] in SERIAL_GROUPS
    for group in ("none", "ops-patrol", "integration"):
        declared = WORKSPACE_WRITE.model_copy(update={"concurrency_group": group})
        assert policy_definition_fields(declared)["concurrency_group"] in SERIAL_GROUPS
    # Non-workspace effects keep their declared group untouched.
    custom = READ_SAFE.model_copy(update={"concurrency_group": "ops-patrol"})
    assert policy_definition_fields(custom)["concurrency_group"] == "ops-patrol"


def test_p3_default_phase3_fields_keep_pre_phase3_wire_and_digest() -> None:
    from app.domain.execution.tool_contract import RecordedContract

    legacy_wire = {
        "capability": "execution",
        "effect": "workspace_write",
        "idempotency": "non_idempotent",
        "approval": "policy",
        "concurrency_group": "filesystem",
        "approval_kind": "tool_effect",
        "approval_prompt_param": None,
        "approval_choices_param": None,
        "approval_feedback_param": None,
    }
    assert WORKSPACE_WRITE.model_dump(mode="json") == legacy_wire
    loaded = ToolExecutionPolicy.model_validate(legacy_wire)
    assert loaded.exposure_tier is ExposureTier.CORE
    assert loaded.activity_type == TOOL_CALL_ACTIVITY
    contract = RecordedContract(
        name="write_file",
        pack="file",
        schema_body={"type": "function"},
        policy=loaded,
        binding_revision="b",
        authority_revision="a",
    )
    assert contract.model_dump(mode="json")["policy"] == legacy_wire
    # Non-default phase-3 values are part of the wire (and so of the digest).
    delegation = DELEGATION_INTERACTIVE.model_dump(mode="json")
    assert delegation["activity_type"] == activity_types.CHILD_RUN_START
    deferred = READ_SAFE.model_copy(update={"exposure_tier": ExposureTier.DEFERRED})
    assert deferred.model_dump(mode="json")["exposure_tier"] == "deferred"
    assert ToolExecutionPolicy.model_validate(deferred.model_dump(mode="json")) == deferred
