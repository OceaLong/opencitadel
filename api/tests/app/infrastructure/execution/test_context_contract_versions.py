"""Model-dispatch contract validation accepts tool contracts v2 and v3 (P4-04).

``write_file``/``replace_in_file`` declare a preview capability and become v3
contracts; a context-protocol Run whose catalog has them must still dispatch.
Any other version fails closed with ``CONTEXT_TOOL_CONTRACT_INCOMPLETE``.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.domain.execution.tool_contract import RecordedContract, execution_contract
from app.domain.services.tools.file import FileTool
from app.domain.services.tools.shell import ShellTool
from app.infrastructure.execution import context_contract_validation
from app.infrastructure.execution.context_contract_validation import ContextContractValidator

RUN_ID = UUID(int=7)


def _contract(cls, name: str) -> RecordedContract:
    method = getattr(cls, name)
    return execution_contract(
        RecordedContract(
            name=name,
            pack=cls.name,
            schema_body=method._tool_schema,
            policy=method._tool_policy,
            binding_revision="b",
            authority_revision="a",
        )
    )


class _Authority:
    def __init__(self, session, *, signing_secret):
        pass

    async def lock(self, boundary):
        return SimpleNamespace(), None


def _validate(monkeypatch, contracts):
    monkeypatch.setattr(context_contract_validation, "ContextRunAuthority", _Authority)
    work = SimpleNamespace(
        db_session=object(),
        evaluation_budget=SimpleNamespace(secret="s"),
        evaluation_recording=SimpleNamespace(connector_binding=AsyncMock()),
    )
    manifest = SimpleNamespace(
        tool_contracts=tuple(contracts),
        tools=tuple(contract.name for contract in contracts),
        boundary=SimpleNamespace(current_run_id=RUN_ID),
    )
    return ContextContractValidator().validate_in_uow(
        work, SimpleNamespace(run_id=RUN_ID), manifest
    )


@pytest.mark.asyncio
async def test_catalog_with_v3_file_writes_passes_model_call_contract_validation(monkeypatch):
    contracts = [
        _contract(FileTool, "write_file"),
        _contract(FileTool, "replace_in_file"),
        _contract(FileTool, "read_file"),
        _contract(ShellTool, "shell_execute"),
    ]
    assert [c.contract_schema_version for c in contracts] == [3, 3, 2, 2]
    await _validate(monkeypatch, contracts)


@pytest.mark.asyncio
async def test_unknown_contract_version_fails_closed(monkeypatch):
    v1 = _contract(FileTool, "read_file").model_copy(update={"contract_schema_version": 1})
    with pytest.raises(ValueError, match="CONTEXT_TOOL_CONTRACT_INCOMPLETE"):
        await _validate(monkeypatch, [v1])
    unknown = _contract(FileTool, "write_file").model_copy(update={"contract_schema_version": 4})
    with pytest.raises(ValueError, match="CONTEXT_TOOL_CONTRACT_INCOMPLETE"):
        await _validate(monkeypatch, [unknown])
