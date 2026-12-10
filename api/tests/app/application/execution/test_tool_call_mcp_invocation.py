"""tool.call binds MCP input requests to its Run, invocation and Activity (P3-10)."""

from types import SimpleNamespace

import pytest

from app.application.execution.activities import tool_call as tool_call_module
from app.application.execution.activities.tool_call import ToolCallActivityHandler
from app.application.ports.mcp_ports import InvocationRef, current_mcp_invocation
from tests.app.application.execution.test_tool_call_trace_context import (
    ACTIVITY,
    INVOCATION,
    ROOT,
    _context,
    _Objects,
    _request,
    _subject,
)


class _Catalog:
    def __init__(self) -> None:
        self.seen: list[InvocationRef | None] = []

    async def invoke(self, payload, context, *, name, arguments, **_bound):
        self.seen.append(current_mcp_invocation())
        return {"success": True, "message": "ok", "data": None}


@pytest.fixture
def contract(monkeypatch):
    async def fake_contract(*_args, **_kwargs):
        return SimpleNamespace(requires_operation=False)

    monkeypatch.setattr(tool_call_module, "load_contract", fake_contract)


@pytest.mark.asyncio
@pytest.mark.usefixtures("contract")
async def test_send_is_bound_to_run_invocation_activity_and_deadline():
    catalog = _Catalog()
    handler = ToolCallActivityHandler(objects=_Objects(), tools=catalog)
    request = _request(ROOT, subject=_subject())

    await handler.execute(request, _context(ROOT))

    assert catalog.seen == [
        InvocationRef(
            run_id=ROOT,
            invocation_id=INVOCATION,
            activity_id=ACTIVITY,
            deadline=request.timeout_at,
            scope_key="user:user-1",
        )
    ]
    assert current_mcp_invocation() is None


@pytest.mark.asyncio
async def test_call_without_subject_binds_the_activity_as_invocation():
    catalog = _Catalog()
    handler = ToolCallActivityHandler(objects=_Objects(), tools=catalog)

    await handler.execute(_request(ROOT), _context(ROOT))

    assert catalog.seen[0].invocation_id == ACTIVITY


@pytest.mark.asyncio
async def test_evaluation_runs_never_bind_an_invocation():
    """No person is prompted from an evaluation Run: its requests stay unbindable."""
    catalog = _Catalog()
    handler = ToolCallActivityHandler(objects=_Objects(), tools=catalog)
    context = _context(ROOT)
    run = context.run.model_copy(update={"source_entity_type": "evaluation_isolated_case"})
    context = context.model_copy(update={"run": run})

    await handler.execute(_request(ROOT), context)

    assert catalog.seen == [None]
