"""MCP ``_meta`` and A2A headers carry the active traceparent (P5-A05)."""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest

from app.application.ports.trace_context import trace_context
from app.domain.execution.trace_identity import span_id_for, trace_id_for, traceparent
from app.domain.models.integration_runtime import MCPRuntime
from app.infrastructure.external.tools.a2a_client import A2AClientManager
from app.infrastructure.external.tools.mcp_client import MCPClientManager

root = UUID("90000000-0000-0000-0000-000000000001")
inv = UUID("70000000-0000-0000-0000-0000000000aa")
EXPECTED = traceparent(trace_id_for(root), span_id_for("invocation", str(inv)))


def _mcp_manager():
    manager = MCPClientManager(
        runtime=MCPRuntime(),
        connect_timeout=timedelta(seconds=7),
        tool_timeout=timedelta(seconds=11),
    )
    manager._canonical_to_source["mcp_srv_tool"] = ("srv", "tool")
    fake_session = AsyncMock()
    fake_session.call_tool = AsyncMock(
        return_value=SimpleNamespace(structuredContent={"ok": True}, content=[], isError=False)
    )
    manager._clients["srv"] = fake_session
    return manager, fake_session.call_tool


@pytest.mark.asyncio
async def test_mcp_invoke_forwards_traceparent_to_meta():  # P5-A05
    manager, call_tool = _mcp_manager()
    with trace_context(root_run_id=root, kind="invocation", identity=str(inv)):
        await manager.invoke("mcp_srv_tool", {"q": 1})
    assert call_tool.await_args_list[0].kwargs["meta"] == {"traceparent": EXPECTED}


@pytest.mark.asyncio
async def test_no_context_sends_no_meta():
    manager, call_tool = _mcp_manager()
    await manager.invoke("mcp_srv_tool", {"q": 1})
    assert call_tool.await_args_list[0].kwargs["meta"] is None


async def _a2a_invoke(*, streaming: bool) -> list[httpx.Request]:
    manager = A2AClientManager(
        connect_timeout=timedelta(seconds=1), tool_timeout=timedelta(seconds=5)
    )
    manager._agent_cards = {
        "remote": {"url": "https://93.184.216.34/a2a", "capabilities": {"streaming": streaming}}
    }
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        result = {"jsonrpc": "2.0", "id": json.loads(request.content)["id"], "result": _MESSAGE}
        if streaming:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text="data: " + json.dumps(result) + "\n\n",
            )
        return httpx.Response(200, json=result)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        manager._httpx_client = client
        outcome = await manager.invoke("remote", "perform operation")
    assert outcome.success is True
    return seen


_MESSAGE = {
    "kind": "message",
    "messageId": "message-1",
    "role": "agent",
    "parts": [{"kind": "text", "text": "completed"}],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_a2a_invoke_forwards_traceparent_header(streaming):
    with trace_context(root_run_id=root, kind="invocation", identity=str(inv)):
        seen = await _a2a_invoke(streaming=streaming)
    assert seen[0].headers["traceparent"] == EXPECTED


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_a2a_without_context_sends_no_traceparent(streaming):
    seen = await _a2a_invoke(streaming=streaming)
    assert "traceparent" not in seen[0].headers
