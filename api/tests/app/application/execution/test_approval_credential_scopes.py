"""Approval card credential scopes (P4-03, spec "凭据范围").

An MCP tool call freezes the names of the credentials the credential proxy
would inject for its server (``url`` / ``header:<name>`` / ``env:<name>`` of
each ``secret://`` reference, with the integration's name); the approval
request carries them to the card. Values never appear. A native tool has none.
"""

from __future__ import annotations

import json
from uuid import UUID, uuid4

import pytest

from app.application.execution.agent_tool_catalog import _BuiltCatalog
from app.application.execution.decisions.tool_intent import approval_gate, parse_tool_call
from app.application.execution.invocation_contracts import credential_scope_entries
from app.domain.models.integration_server import MCPServerRecord
from app.domain.models.secret_ref import secret_ref_for
from app.domain.models.tool_result import ToolResult
from app.domain.runtime_policy import ActivityExecutionPolicy
from app.domain.services.tools.mcp import MCPTool
from app.domain.utils.integration_runtime_builder import mcp_records_to_runtime
from tests.app.application.execution import test_mcp_tool_preview as harness
from tests.app.application.execution.test_tool_preview import _apply, _state
from tests.app.domain.services.tools.test_mcp_preview import _Manager, _Pool, _tool
from tests.app.infrastructure.execution.test_approval_preview_projection import (
    _values as projected_row,
)

TOKEN_REF = secret_ref_for(uuid4())
URL_REF = secret_ref_for(uuid4())
RECORD = MCPServerRecord(
    id="srv-tickets",
    name="tickets",
    url="http://tickets.invalid/mcp",
    headers={"Authorization": TOKEN_REF, "Accept": "application/json"},
    env={"TICKETS_TOKEN": secret_ref_for(uuid4())},
)


class _Server(harness._Server):
    def __init__(self, record: MCPServerRecord) -> None:
        super().__init__()
        self.record = record

    async def build(self, *args, **kwargs) -> _BuiltCatalog:
        manager = _Manager([_tool("close")], {harness.TOOL: ToolResult(success=True, data={})})
        pack = MCPTool(_Pool(manager))
        await pack.initialize(
            mcp_records_to_runtime([self.record]), policy=ActivityExecutionPolicy()
        )
        return _BuiltCatalog(packs=[pack], fingerprint="fp")


@pytest.fixture
def frozen_mcp_call(monkeypatch):
    async def freeze(record: MCPServerRecord):
        monkeypatch.setattr(harness, "RECORD", record)
        return await harness._frozen(_Server(record))

    return freeze


@pytest.mark.asyncio
async def test_mcp_write_tool_approval_card_shows_integration_credential_scope(frozen_mcp_call):
    setup = await frozen_mcp_call(RECORD)

    assert setup.call.requires_approval
    expected = [
        {"integration_name": "tickets", "scope": "header:Authorization"},
        {"integration_name": "tickets", "scope": "env:TICKETS_TOKEN"},
    ]
    assert setup.raw["credential_scopes"] == expected

    gate = approval_gate(
        _state(setup.context.run.run_id),
        setup.call,
        tool_key="tool:0:0:call-1",
        activity_id=UUID(int=102),
    )
    payload = gate.request.payload
    assert payload["credential_scopes"] == expected
    _, accepted = _apply(_state(setup.context.run.run_id), gate.request)
    requested = accepted.events[-1]
    assert requested.event_type == "ApprovalRequested"
    assert requested.public_payload["credential_scopes"] == expected
    # Names only: no reference or value reaches the frozen call or the event.
    frozen = json.dumps([setup.raw, requested.public_payload])
    assert TOKEN_REF not in frozen
    assert "secret://" not in frozen
    assert "Accept" not in json.dumps(expected)
    # The inbox projection row carries exactly these names for the card.
    row = await projected_row(dict(requested.public_payload))
    assert row["credential_scopes"] == expected


@pytest.mark.asyncio
async def test_url_reference_is_listed_as_url_scope(frozen_mcp_call):
    record = RECORD.model_copy(update={"url": URL_REF, "headers": None, "env": None})
    setup = await frozen_mcp_call(record)

    assert setup.raw["credential_scopes"] == [{"integration_name": "tickets", "scope": "url"}]


@pytest.mark.asyncio
async def test_mcp_tool_without_secret_references_freezes_no_scopes(frozen_mcp_call):
    record = RECORD.model_copy(update={"headers": {"Accept": "application/json"}, "env": None})
    setup = await frozen_mcp_call(record)

    assert "credential_scopes" not in setup.raw
    assert setup.call.credential_scopes == ()


def test_native_tool_call_has_no_credential_scopes():
    raw = {
        "call_id": "call-1",
        "name": "shell_execute",
        "arguments": {"command": "ls"},
        "requires_approval": True,
        "risk_summary": "workspace_write: shell_execute",
    }
    call = parse_tool_call(raw)
    assert call is not None
    assert call.credential_scopes == ()
    gate = approval_gate(
        _state(uuid4()), call, tool_key="tool:0:0:call-1", activity_id=UUID(int=103)
    )
    assert "credential_scopes" not in gate.request.payload


def test_scope_entries_are_bounded_and_redacted():
    leaked = "header:ghp_" + "a" * 36
    entries = credential_scope_entries(
        [
            {"integration_name": "tickets", "scope": leaked},
            {"integration_name": "", "scope": "env:X"},
            {"integration_name": "tickets", "scope": "env:X", "value": "never"},
            "not-a-mapping",
        ]
    )
    assert entries[0]["integration_name"] == "tickets"
    assert "ghp_" not in entries[0]["scope"]
    assert entries[1] == {"integration_name": "tickets", "scope": "env:X"}
    assert len(entries) == 2
    assert len(credential_scope_entries([{"integration_name": "a", "scope": "b"}] * 40)) == 32
