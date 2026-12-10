"""MCP dry-run previews (P4-04): a server-provided ``x-preview`` companion.

A remote tool previews only when its server lists a companion -- named
``{tool}.x-preview`` or referenced by ``_meta["x-preview"]`` -- and the
companion is not annotated as writing. The preview calls the companion only,
never the tool itself, and declares the companion as its read so the catalog
gates it through the read policy.
"""

from typing import Any

import pytest
from mcp.types import Tool, ToolAnnotations

from app.domain.execution.preview import PreviewUnavailable
from app.domain.models.tool_policy import (
    CONSERVATIVE_TOOL_POLICY,
    ApprovalMode,
    ToolEffect,
)
from app.domain.models.tool_result import ToolResult
from app.domain.runtime_policy import ActivityExecutionPolicy
from app.domain.services.tools.capability_policy import INTEGRATION_READ
from app.domain.services.tools.mcp import MCPTool

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False)
# An external write the administrator auto-approves: still never a dry run.
AUTO_APPROVED_WRITE = CONSERVATIVE_TOOL_POLICY.model_copy(
    update={"effect": ToolEffect.EXTERNAL_WRITE, "approval": ApprovalMode.NEVER}
)


def _tool(name: str, *, meta=None, annotations=None) -> Tool:
    return Tool(
        name=name,
        inputSchema={"type": "object", "properties": {"id": {"type": "string"}}},
        annotations=annotations,
        _meta=meta,
    )


class _Manager:
    def __init__(
        self,
        tools: list[Tool],
        results: dict[str, ToolResult] | None = None,
        policies: dict[str, Any] | None = None,
    ) -> None:
        self._raw = {"tickets": tools}
        # Administrator classification by source name; companions default to a read.
        self._policies = policies or {}
        self._results = results or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.connection_errors: dict[str, str] = {}
        self._canonical = {f"mcp_tickets_{t.name.replace('.', '_')}": t.name for t in tools}

    @property
    def tools(self):
        return self._raw

    async def get_all_tools(self):
        return [
            {"type": "function", "function": {"name": name, "description": "", "parameters": {}}}
            for name in self._canonical
        ]

    def get_tool_source(self, tool_name):
        source = self._canonical.get(tool_name)
        return ("tickets", source) if source else None

    def get_tool_policy(self, tool_name):
        source = self._canonical.get(tool_name, "")
        default = (
            INTEGRATION_READ
            if source.endswith(".x-preview") or source.startswith("plan_")
            else CONSERVATIVE_TOOL_POLICY
        )
        return self._policies.get(source, default)

    async def invoke(self, tool_name, arguments, *, allow_task=True):
        self.calls.append((tool_name, arguments))
        # P3-10: a dry-run companion is never run as a long MCP Task.
        assert allow_task is False or not tool_name.endswith("x-preview")
        return self._results.get(tool_name, ToolResult(success=True, data={"would": "close"}))

    async def cleanup(self):
        return None


class _Pool:
    def __init__(self, manager: _Manager) -> None:
        self.manager = manager

    async def acquire(self, runtime, *, policy):
        return self.manager


async def _pack(tools: list[Tool], policies=None, **results) -> tuple[MCPTool, _Manager]:
    manager = _Manager(tools, results or None, policies)
    pack = MCPTool(_Pool(manager))
    await pack.initialize(policy=ActivityExecutionPolicy())
    return pack, manager


@pytest.mark.asyncio
async def test_named_companion_makes_the_tool_a_dry_run_preview():
    pack, manager = await _pack([_tool("close"), _tool("close.x-preview", annotations=READ)])

    descriptor = pack.get_tool_descriptor("mcp_tickets_close")
    assert descriptor.policy.preview_capability == "dry_run"

    body = await pack.preview("mcp_tickets_close", id="T-1")

    assert body.kind == "dry_run"
    assert body.body["preview_tool"] == "mcp_tickets_close_x-preview"
    assert body.body["result"] == {"would": "close"}
    # Only the companion ran -- never the effectful tool.
    assert [name for name, _ in manager.calls] == ["mcp_tickets_close_x-preview"]
    assert manager.calls[0][1] == {"id": "T-1"}


@pytest.mark.asyncio
async def test_meta_x_preview_names_the_companion():
    pack, manager = await _pack(
        [_tool("close", meta={"x-preview": "plan_close"}), _tool("plan_close", annotations=READ)]
    )

    assert pack.get_tool_descriptor("mcp_tickets_close").policy.preview_capability == "dry_run"
    await pack.preview("mcp_tickets_close", id="T-1")
    assert [name for name, _ in manager.calls] == ["mcp_tickets_plan_close"]


@pytest.mark.asyncio
async def test_without_a_companion_the_tool_has_no_preview():
    pack, manager = await _pack([_tool("close")])

    assert pack.get_tool_descriptor("mcp_tickets_close").policy.preview_capability == "none"
    with pytest.raises(PreviewUnavailable) as raised:
        await pack.preview("mcp_tickets_close", id="T-1")
    assert raised.value.reason == "not_previewable"
    assert manager.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("annotations", "policies"),
    [
        (None, None),  # unannotated
        (ToolAnnotations(readOnlyHint=False), None),
        (ToolAnnotations(readOnlyHint=True, destructiveHint=True), None),
        (READ, {"close.x-preview": AUTO_APPROVED_WRITE}),  # annotated read, classified write
        (READ, {"close.x-preview": CONSERVATIVE_TOOL_POLICY}),  # unclassified
    ],
    ids=["unannotated", "read_only_false", "destructive", "auto_approved_write", "unclassified"],
)
async def test_a_companion_that_is_not_a_classified_read_is_not_a_preview(annotations, policies):
    pack, manager = await _pack(
        [_tool("close"), _tool("close.x-preview", annotations=annotations)], policies
    )

    assert pack.get_tool_descriptor("mcp_tickets_close").policy.preview_capability == "none"
    assert pack.preview_reads("mcp_tickets_close", {"id": "T-1"}) is None
    with pytest.raises(PreviewUnavailable):
        await pack.preview("mcp_tickets_close", id="T-1")
    assert manager.calls == []


@pytest.mark.asyncio
async def test_preview_declares_the_companion_call_as_its_read():
    pack, _ = await _pack([_tool("close"), _tool("close.x-preview", annotations=READ)])

    assert pack.preview_reads("mcp_tickets_close", {"id": "T-1"}) == (
        "mcp_tickets_close_x-preview",
        {"id": "T-1"},
    )
    assert pack.preview_reads("mcp_tickets_close_x-preview", {"id": "T-1"}) is None


@pytest.mark.asyncio
async def test_failed_companion_call_is_preview_unavailable():
    pack, _ = await _pack(
        [_tool("close"), _tool("close.x-preview", annotations=READ)],
        **{"mcp_tickets_close_x-preview": ToolResult(success=False, message="boom")},
    )

    with pytest.raises(PreviewUnavailable) as raised:
        await pack.preview("mcp_tickets_close", id="T-1")
    assert raised.value.reason == "dry_run_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "allowed"),
    [(INTEGRATION_READ, True), (AUTO_APPROVED_WRITE, False)],
    ids=["classified_read", "auto_approved_write"],
)
@pytest.mark.parametrize(
    "grant",
    [
        None,
        # A grant that admits the tool but not its companion read (P4-05).
        {"tools": ["close"], "integrations": ["mcp:srv-tickets"], "kb_versions": []},
    ],
    ids=["no_grant", "grant_without_companion"],
)
async def test_catalog_preview_read_must_itself_be_read_only(policy, allowed, grant):
    """``_require_preview_read`` refuses a read whose contract is not read-only,
    even when the policy evaluator would allow it without approval, and a read
    outside the Run's grant."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.application.execution.agent_tool_catalog import AgentToolCatalog

    evaluator = SimpleNamespace(
        evaluate_tool=AsyncMock(return_value=SimpleNamespace(outcome="allow"))
    )
    catalog = SimpleNamespace(
        _contract_capture=SimpleNamespace(
            describe=AsyncMock(
                return_value=[
                    SimpleNamespace(
                        policy=policy,
                        pack="mcp",
                        connector_bindings={"srv-tickets": "b" * 64},
                    )
                ]
            )
        ),
        _uow_factory=None,
        _policy_service=lambda: evaluator,
    )
    pack = SimpleNamespace(
        preview_reads=lambda name, arguments: ("close_preview", arguments),
        has_tool=lambda name: True,
    )

    call = AgentToolCatalog._require_preview_read(
        catalog, SimpleNamespace(), pack, "close", {"id": "T-1"}, invocation=None, grant=grant
    )
    if allowed and grant is None:
        await call
        evaluator.evaluate_tool.assert_awaited_once()
    else:
        with pytest.raises(PreviewUnavailable) as raised:
            await call
        assert raised.value.reason == "read_not_permitted"
        evaluator.evaluate_tool.assert_not_awaited()
