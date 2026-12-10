"""A sandbox that cannot be admitted is a typed, terminal tool.call failure (P4-A19)."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.execution.activities import tool_call as tool_call_module
from app.application.execution.activities.tool_call import ToolCallActivityHandler
from app.domain.execution.tool_contract import ToolApprovalSubject
from app.infrastructure.external.sandbox.admission import SandboxAdmissionError
from tests.app.application.execution.test_agent_tool_catalog import CONTEXT
from tests.app.application.execution.test_conversation_activities import request

pytestmark = pytest.mark.asyncio


class _Objects:
    def __init__(self) -> None:
        self.written = []

    async def load_input(self, *, key, expected_digest):
        return {"session_id": "session-1", "mode": "agent"}

    async def put_result(self, activity_id, payload, **_ownership):
        self.written.append(payload)
        return f"result://{activity_id}"


class _Tools:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    async def invoke(self, *_args, **_kwargs):
        self.calls += 1
        raise self.error


def _subject() -> dict:
    return ToolApprovalSubject(
        invocation_id=uuid4(),
        originating_activity_id=uuid4(),
        tool_call_id="call-1",
        tool_name="shell_execute",
        contract_ref="contract://1",
        contract_object_digest="b" * 64,
        contract_digest="c" * 64,
        arguments_digest="d" * 64,
        target_digest="e" * 64,
        scope_digest="f" * 64,
        authorization_epoch="0" * 63 + "1",
    ).model_dump(mode="json")


async def test_missing_runtime_class_fails_the_tool_call_with_its_code(monkeypatch) -> None:
    async def contract(*_args, **_kwargs):
        return SimpleNamespace(requires_operation=False)

    monkeypatch.setattr(tool_call_module, "load_contract", contract)
    error = SandboxAdmissionError(
        "RUNTIME_CLASS_MISSING",
        "gvisor",
        diagnostic="RuntimeClass 'gvisor' not found; check `kubectl get runtimeclass`",
    )
    tools = _Tools(error)
    objects = _Objects()
    handler = ToolCallActivityHandler(objects=objects, tools=tools)
    arguments = {"session_id": "s", "exec_dir": "/home/ubuntu", "command": "ls"}
    payload = {
        "tool_call": {"call_id": "call-1", "name": "shell_execute", "arguments": arguments},
        "subject": _subject(),
    }

    outcome = await handler.execute(request("tool.call", input_payload=payload), CONTEXT)

    assert tools.calls == 1
    # Terminal and typed: not ACTIVITY_HANDLER_ERROR, not deferred/retried.
    assert outcome.status == "failed"
    assert outcome.failure_code == "RUNTIME_CLASS_MISSING"
    assert outcome.public_data == {
        "status": "not_sent",
        "tool_name": "shell_execute",
        "sandbox_fault": {
            "code": "RUNTIME_CLASS_MISSING",
            "diagnostic": "RuntimeClass 'gvisor' not found; check `kubectl get runtimeclass`",
        },
    }
    assert objects.written == []
