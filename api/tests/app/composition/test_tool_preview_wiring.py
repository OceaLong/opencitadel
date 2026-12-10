"""P4-04 wiring: the kernel admits tool.preview and only Agent v4 declares it."""

from unittest.mock import MagicMock

from app.application.execution import activity_types
from app.application.execution.activities.tool_call import ToolCallActivityHandler
from app.application.execution.activities.tool_preview import ToolPreviewActivityHandler
from app.application.execution.decisions.agent_v3 import plan_agent_v3
from app.composition.execution_definitions import (
    build_code_definitions,
    initial_definition_heads,
    worker_capabilities,
)
from app.domain.execution.definition import DefinitionManifest
from app.domain.execution.family import RunFamily


def _types(manifest) -> set[str]:
    return {item.activity_type for item in manifest.handlers}


def test_kernel_registers_the_tool_preview_handler_on_the_tool_catalog(monkeypatch):
    import app.composition.kernel as kernel

    handlers = []
    monkeypatch.setattr(kernel, "create_activity_registry", lambda *items: handlers.extend(items))
    shared = MagicMock()
    shared.context_runtime.handlers.return_value = ()
    kernel._build_activity_registry(shared)
    [preview] = [item for item in handlers if isinstance(item, ToolPreviewActivityHandler)]
    [tool_call] = [item for item in handlers if isinstance(item, ToolCallActivityHandler)]
    assert preview.activity_type == activity_types.TOOL_PREVIEW
    # The dry run and the send use the same catalog (same contract binding).
    assert preview._tools is tool_call._tools
    assert preview._objects is shared.activity_objects
    # Every handler a released Agent definition declares is admitted.
    admitted = {item.activity_type for item in handlers}
    registry = build_code_definitions()
    for manifest in registry.manifests:
        if manifest.family == RunFamily.AGENT:
            assert (
                _types(manifest)
                - {
                    activity_types.CONTEXT_PREPARE,
                    activity_types.CONTEXT_COMPACT,
                }
                <= admitted
            )


def test_agent_v4_is_v3_plus_tool_preview_and_v1_to_v3_are_unchanged():
    registry = build_code_definitions()
    agent = {
        value.definition_version: value
        for value in registry.manifests
        if value.family == RunFamily.AGENT
    }
    assert set(agent) == {1, 2, 3, 4, 5}
    v3, v4 = agent[3], agent[4]
    assert _types(v4) == _types(v3) | {activity_types.TOOL_PREVIEW}
    assert all(activity_types.TOOL_PREVIEW not in _types(agent[n]) for n in (1, 2, 3))
    assert (v4.planner_version, v4.compiler_version, v4.context_protocol_version) == (
        "agent.v4",
        v3.compiler_version,
        v3.context_protocol_version,
    )
    assert v4.context_policy == v3.context_policy
    assert v4.summary_purposes == v3.summary_purposes
    assert registry.resolve(v4.pin).planner is plan_agent_v3
    restored = DefinitionManifest.model_validate(v4.model_dump(mode="json"))
    assert restored.pin == v4.pin
    capabilities = worker_capabilities(registry, worker_id="w", boot_id="b")
    assert capabilities.supports(v4)
    # Ask gains no preview definition.
    ask = [value for value in registry.manifests if value.family == RunFamily.ASK]
    assert {value.definition_version for value in ask} == {1, 2, 3}


def test_new_installations_take_the_latest_agent_definition_as_their_initial_head():
    heads = {value.family: value for value in initial_definition_heads(build_code_definitions())}
    # v4 was the phase-4 preview head; v5 (safety.classify) supersedes it.
    assert heads[RunFamily.AGENT].definition_version == 5
    assert heads[RunFamily.ASK].definition_version == 3
