"""MCP dry-run previews end to end (P4-04): freeze -> tool.preview -> card -> send.

An MCP tool whose server lists a usable ``x-preview`` companion (annotated
read-only, classified ``read_only`` by the administrator) freezes a v3
contract with ``preview_capability="dry_run"``. ``tool.preview`` calls only the
companion and the approval card carries the ready preview. If the companion
stops qualifying, or its dry run changes, between freeze and send, the send
recomputes and nothing is sent.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from mcp.types import ToolAnnotations

from app.application.execution.activities.model_call import _normalize_tool_calls
from app.application.execution.activities.tool_preview import ToolPreviewActivityHandler
from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.agent_tool_catalog import AgentToolCatalog, _BuiltCatalog
from app.application.execution.decisions.tool_intent import approval_gate, parse_tool_call
from app.application.execution.invocation_contracts import freeze_calls
from app.application.execution.policy_evaluation import PolicyEvaluationService
from app.domain.execution.activity import ActivityRequest
from app.domain.models.integration_server import MCPServerRecord
from app.domain.models.tool_result import ToolResult
from app.domain.runtime_policy import ActivityExecutionPolicy
from app.domain.services.tools.mcp import MCPTool
from app.domain.utils.integration_runtime_builder import mcp_records_to_runtime
from tests.app.application.execution.test_policy_evaluation import _Revisions, _Storage
from tests.app.application.execution.test_tool_preview import (
    NOW,
    _activity_request,
    _apply,
    _context,
    _gate,
    _settle,
    _state,
)
from tests.app.application.execution.test_tool_preview import _send as _send_call
from tests.app.domain.services.tools.test_mcp_preview import READ, _Manager, _Pool, _tool

TOOL = "mcp_tickets_close"
_MODEL_ID = UUID(int=101)
COMPANION = "mcp_tickets_close_x-preview"
ARGUMENTS = {"id": "T-1"}
RECORD = MCPServerRecord(id="srv-tickets", name="tickets", url="http://tickets.invalid/mcp")


class _Server:
    """The remote server as it is listed each time the catalog is (re)built."""

    def __init__(self) -> None:
        self.companion_annotations = READ
        self.dry_run = {"would_close": "T-1", "watchers": 2}
        self.calls: list[str] = []

    async def build(self, *args, **kwargs) -> _BuiltCatalog:
        tools = [_tool("close"), _tool("close.x-preview", annotations=self.companion_annotations)]
        manager = _Manager(tools, {COMPANION: ToolResult(success=True, data=dict(self.dry_run))})
        invoke = manager.invoke

        async def recorded(name, arguments, **options):
            self.calls.append(name)
            return await invoke(name, arguments, **options)

        manager.invoke = recorded
        pack = MCPTool(_Pool(manager))
        await pack.initialize(mcp_records_to_runtime([RECORD]), policy=ActivityExecutionPolicy())
        return _BuiltCatalog(packs=[pack], fingerprint="fp")


async def _frozen(server: _Server, *, model_id: UUID = _MODEL_ID):
    context = _context()
    authority = {
        "scope": context.run.owner_scope.model_dump(mode="json"),
        "authorization_epoch": "a" * 64,
    }
    uow = SimpleNamespace(
        execution_usage=SimpleNamespace(
            invocation_authority=AsyncMock(return_value=authority), authorize_tool=AsyncMock()
        ),
        evaluation_recording=SimpleNamespace(connector_binding=AsyncMock(return_value="b" * 64)),
        mcp_server=SimpleNamespace(get_by_id=AsyncMock(return_value=RECORD)),
        commit=AsyncMock(),
    )

    @asynccontextmanager
    async def factory():
        yield uow

    catalog = object.__new__(AgentToolCatalog)
    catalog._uow_factory = factory
    catalog._contract_capture = None
    catalog._replay = None
    catalog._isolated = None
    catalog._policy_evaluation = PolicyEvaluationService(cedar_revisions=_Revisions())
    catalog._build = AsyncMock(side_effect=server.build)
    snapshot = await catalog.definitions({}, context)
    objects = ActivityObjectStore(_Storage())
    ref, body_digest = await objects.put_input(
        context.run.run_id, {"mode": "agent", "session_id": "session"}
    )
    model = ActivityRequest(
        activity_id=model_id,
        activity_type="model.call",
        aggregate_type="run",
        aggregate_id=str(context.run.run_id),
        generation=0,
        timeout_at=NOW + timedelta(minutes=5),
        input_ref=ref,
        input_digest=body_digest,
    )
    calls = _normalize_tool_calls(
        [{"id": "call-1", "function": {"name": TOOL, "arguments": ARGUMENTS}}],
        snapshot.definitions,
    )
    await freeze_calls(objects, model, snapshot, calls)
    return SimpleNamespace(
        context=context,
        catalog=catalog,
        objects=objects,
        model=model,
        raw=calls[0],
        call=parse_tool_call(calls[0]),
        factory=factory,
    )


async def _previewed(setup):
    outcomes: dict = {}
    state = _state(setup.context.run.run_id)
    gate = _gate(state, setup.call, outcomes)
    assert gate.request is not None
    state, _ = _apply(state, gate.request)
    request = _activity_request(state, gate.request).model_copy(
        update={"input_ref": setup.model.input_ref, "input_digest": setup.model.input_digest}
    )
    outcome = await ToolPreviewActivityHandler(objects=setup.objects, tools=setup.catalog).execute(
        request, setup.context
    )
    outcomes[request.activity_id] = dict(outcome.decision_data)
    state, _ = _settle(state, request.activity_id, outcome)
    return state, outcome, outcomes


@pytest.mark.asyncio
async def test_mcp_companion_dry_run_reaches_the_approval_card():
    server = _Server()
    setup = await _frozen(server)
    # The frozen contract carries the server's dry run.
    assert setup.raw["preview_capability"] == "dry_run"
    assert setup.call.requires_approval

    state, outcome, outcomes = await _previewed(setup)

    assert outcome.status == "succeeded"
    assert outcome.public_data["kind"] == "dry_run"
    assert "would_close" in outcome.public_data["summary"]
    # Only the companion ran; the effectful tool was never called.
    assert server.calls == [COMPANION]
    gate = _gate(state, setup.call, outcomes)
    approval = approval_gate(
        state, setup.call, tool_key="tool:0:0:call-1", activity_id=UUID(int=102), preview=gate
    )
    payload = approval.request.payload
    assert payload["preview_status"] == "ready"
    assert payload["preview_digest"] == outcome.public_data["preview_digest"]
    assert "would_close" in payload["preview_summary"]
    _, accepted = _apply(state, approval.request)
    assert accepted.events[-1].public_payload["preview_status"] == "ready"


async def _approved(server: _Server):
    setup = await _frozen(server)
    state, _, outcomes = await _previewed(setup)
    return setup, _gate(state, setup.call, outcomes).subject


@pytest.mark.asyncio
async def test_unchanged_companion_dry_run_sends_once():
    server = _Server()
    setup, subject = await _approved(server)
    server.calls.clear()

    outcome = await _send_call(setup, subject, ARGUMENTS)

    assert outcome.status == "succeeded"
    assert server.calls == [COMPANION, TOOL]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    ["companion_now_writes", "companion_unannotated", "dry_run_changed"],
)
async def test_companion_change_between_freeze_and_send_is_not_sent(change):
    server = _Server()
    setup, subject = await _approved(server)
    server.calls.clear()
    if change == "companion_now_writes":
        server.companion_annotations = ToolAnnotations(readOnlyHint=False)
    elif change == "companion_unannotated":
        server.companion_annotations = None
    else:
        server.dry_run = {"would_close": "T-1", "watchers": 3}

    outcome = await _send_call(setup, subject, ARGUMENTS)

    assert outcome.status == "failed"
    assert outcome.public_data["status"] == "not_sent"
    assert TOOL not in server.calls
    if change == "dry_run_changed":
        assert outcome.failure_code == "TOOL_PREVIEW_CHANGED"
    else:
        # The tool no longer previews: its contract is not the frozen one.
        assert outcome.failure_code == "TOOL_CONTRACT_CHANGED"
