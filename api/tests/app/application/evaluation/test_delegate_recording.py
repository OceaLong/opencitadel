"""Decision 13: a recording keeps an ``agent_delegate`` result as replay serves it.

The source Run's delegate call result (the child's fenced summary, artifact refs and
``child_run_id``) is recorded with the delegate result schema, so replay serves the
same tool result the source Run's model saw, and no child is re-run.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.domain.evaluation.recording import RecordedContract
from app.domain.services.tools.capability_policy import DELEGATION_INTERACTIVE
from app.domain.services.tools.delegate_tool import DELEGATE_TOOL_NAME
from app.domain.services.tools.untrusted import wrap_untrusted_text

CALL_ID = "call-delegate"
ARGUMENTS = {"brief": "Summarize the order record."}
DELEGATE_RESULT = {
    "success": True,
    # As the child-Run activity returns it: the child's answer fenced as untrusted.
    "summary": wrap_untrusted_text("The order amount is 1,284.50 EUR."),
    "artifact_refs": ["a1b2c3"],
    "citations": [],
    "child_run_id": "00000000-0000-0000-0000-00000000c41d",
}


def _contract() -> RecordedContract:
    return RecordedContract(
        name=DELEGATE_TOOL_NAME,
        pack="delegate",
        schema_body={
            "type": "function",
            "function": {
                "name": DELEGATE_TOOL_NAME,
                "parameters": {"type": "object", "properties": {"brief": {"type": "string"}}},
            },
        },
        policy=DELEGATION_INTERACTIVE,
        binding_revision="1",
        authority_revision="1",
    )


async def _record(result: dict, allowed: list[str]) -> dict:
    from app.application.evaluation.recording_worker import RecordingWorker

    contract = _contract()
    retrieval = SimpleNamespace(
        step_id="retrieval", activity_id=uuid4(), parent_step_id=None, status="completed"
    )
    model = SimpleNamespace(
        step_id="model", activity_id=uuid4(), parent_step_id=None, status="completed"
    )
    delegate = SimpleNamespace(
        step_id="delegate", activity_id=uuid4(), parent_step_id="model", status="completed"
    )
    contents = {
        ("retrieval", "input"): {"context": {"message": "q"}},
        ("retrieval", "output"): {
            "kind": "retrieval",
            "message": {"content": json.dumps({"query": "q", "sources": []})},
        },
        ("model", "input"): {"request": {"round": 0}},
        ("model", "output"): {
            "kind": "model",
            "message": {"tool_calls": [{"id": CALL_ID, "function": {"name": DELEGATE_TOOL_NAME}}]},
        },
        # The child_run.start activity's request and its tool-shaped result body.
        ("delegate", "input"): {
            "request": {
                "tool_call": {
                    "call_id": CALL_ID,
                    "name": DELEGATE_TOOL_NAME,
                    "arguments": ARGUMENTS,
                }
            }
        },
        ("delegate", "output"): {"kind": "tool", "message": {"content": json.dumps(result)}},
    }
    objects: dict[str, bytes] = {}

    class Source:
        async def steps(self, *args):
            return "cut", [retrieval, model, delegate]

        async def complete(self, scope, run, step, at, phase):
            return contents[(step, phase)], False, uuid4()

    class Repo:
        async def content_identity(self, scope, run, identity):
            return hashlib.sha256(str(identity).encode()).hexdigest()

        async def captured(self, *args):
            return {"fingerprint": "catalog", "contracts": [contract.model_dump(mode="json")]}

    class Dataset:
        async def authorize(self, *args, **kwargs):
            return None

    @asynccontextmanager
    async def uow(*args):
        yield SimpleNamespace(evaluation_dataset=Dataset(), evaluation_recording=Repo())

    class Lifecycle:
        async def put(self, *args, body, **kwargs):
            identity = uuid4()
            objects[str(identity)] = body
            return identity, hashlib.sha256(body).hexdigest(), len(body)

    service = SimpleNamespace(source=Source(), auth=lambda *args: None, uow_factory=uow)
    manifest = await RecordingWorker(service, Lifecycle())._generate(
        "scope",
        "principal",
        {
            "id": uuid4(),
            "source_run_id": uuid4(),
            "selection": [
                {"tool": "__retrieval__", "allowed_fields": ["query", "sources"]},
                {"tool": DELEGATE_TOOL_NAME, "allowed_fields": allowed},
            ],
        },
        uuid4(),
    )
    slot = next(s for s in manifest.slots if s.tool == DELEGATE_TOOL_NAME)
    return json.loads(objects[str(slot.object_id)])


@pytest.mark.asyncio
async def test_decision13_delegate_result_is_recorded_with_its_summary_and_child_identity():
    recorded = await _record(
        DELEGATE_RESULT, ["success", "summary", "artifact_refs", "citations", "child_run_id"]
    )
    # Exactly the source Run's tool result, plus the simulated-effect marker every
    # non-read-only recorded result carries.
    marker = {"simulated_effect", "recording_revision"}
    assert {key: value for key, value in recorded.items() if key not in marker} == DELEGATE_RESULT


@pytest.mark.asyncio
async def test_decision13_failed_delegation_result_is_recordable():
    failed = {
        "success": False,
        "failure_kind": "CHILD_RUN_FAILED",
        "failure_code": "PROVIDER_UNAVAILABLE",
        "child_run_id": "00000000-0000-0000-0000-00000000c41d",
    }
    recorded = await _record(failed, ["success", "failure_kind", "failure_code", "child_run_id"])
    assert recorded["failure_code"] == "PROVIDER_UNAVAILABLE"
    assert recorded["child_run_id"] == failed["child_run_id"]
