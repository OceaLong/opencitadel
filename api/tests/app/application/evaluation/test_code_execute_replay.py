"""P3-A22: a recorded code_execute replays aligned on (code_invocation_id, ordinal).

Replay serves the recorded code_execute result; the script never runs again
and no callback reaches a tool (zero live callbacks).
"""

from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest

from app.application.evaluation.replay_runtime import ReplayRuntime
from app.application.execution.activities.tool_call import ToolCallActivityHandler
from app.domain.evaluation.configuration import digest
from app.domain.evaluation.errors import ReplayMismatch
from app.domain.evaluation.recording import (
    MatchRule,
    RecordedContract,
    RecordingSlot,
    align_code_sub_invocations,
    canonical,
    code_callback_slot,
    recording_key,
)
from app.domain.execution.activity import ActivityRequest
from app.domain.services.tools.capability_policy import CODE_EXECUTE_INTERACTIVE
from app.domain.services.tools.code_execute_tool import CODE_EXECUTE_TOOL_NAME

SOURCE_CODE_INVOCATION = UUID(int=501)
REPLAY_CODE_INVOCATION = UUID(int=902)
RUN_ID = UUID(int=77)
CALL_ID = "call-code"
ARGUMENTS = {"source": "import opencitadel_tools\nprint(1)", "timeout_s": 30}


def _sub(ordinal: int, tool_name: str = "kb_search") -> dict:
    return {
        "ordinal": ordinal,
        "invocation_id": str(uuid5(SOURCE_CODE_INVOCATION, f"callback:{ordinal}")),
        "tool_name": tool_name,
        "contract_digest": "c" * 64,
        "args_digest": digest({"query": f"q{ordinal}"}),
        "result_digest": "d" * 64,
        "duration_ms": 3,
        "status": "succeeded",
    }


def _recorded(subs: list[dict]) -> dict:
    return {
        "success": True,
        "message": "",
        "data": {"exit_code": 0, "stdout_excerpt": "5 hits", "stdout_ref": "/tmp/out"},
        "sub_invocations": subs,
    }


def _contract() -> RecordedContract:
    return RecordedContract(
        name=CODE_EXECUTE_TOOL_NAME,
        pack="code_execute",
        schema_body={
            "type": "function",
            "function": {
                "name": CODE_EXECUTE_TOOL_NAME,
                "parameters": {
                    "type": "object",
                    "properties": {"source": {"type": "string"}, "timeout_s": {"type": "integer"}},
                },
            },
        },
        policy=CODE_EXECUTE_INTERACTIVE,
        binding_revision="1",
        authority_revision="1",
    )


def _harness(body: bytes):
    contract = _contract()
    version = uuid4()
    slot = RecordingSlot(
        id=uuid4(),
        tool=CODE_EXECUTE_TOOL_NAME,
        contract_digest=contract.digest,
        match_key=recording_key(
            CODE_EXECUTE_TOOL_NAME, contract.digest, ARGUMENTS, "root", 0, parallel_group="round:0"
        ),
        rule=MatchRule(),
        branch="root",
        parallel_group="round:0",
        ordinal=0,
        object_id=uuid4(),
        result_digest=hashlib.sha256(body).hexdigest(),
        result_bytes=len(body),
        simulated_effect=True,
    )
    consumed: dict = {}

    class Repo:
        async def lock_call(self, *args):
            return None

        async def consumed(self, scope, run_id, activity_id):
            return consumed.get(activity_id)

        async def consume(self, scope, run_id, activity_id, version_id, slot_):
            consumed[activity_id] = {
                "slot_id": slot_.id,
                "match_key": slot_.match_key,
                "version_id": version_id,
            }

        async def object(self, *args):
            return {
                "storage_key": "recorded",
                "digest": slot.result_digest,
                "size_bytes": len(body),
            }

    class Uow:
        async def commit(self):
            return None

    class Authority:
        async def binding(self, run):
            return {"admission": {}}

        @asynccontextmanager
        async def open(self, context):
            yield SimpleNamespace(
                scope="scope",
                authorization="auth",
                admission={"tool_names": [CODE_EXECUTE_TOOL_NAME]},
                manifest=SimpleNamespace(
                    id=version, revision=1, contracts=(contract,), slots=(slot,), pins=()
                ),
                repo=Repo(),
                uow=Uow(),
            )

        async def approve(self, *args, **kwargs):
            return None

    class Objects:
        async def get_bytes(self, key):
            assert key == "recorded"
            return body

    parent_activity = uuid5(NAMESPACE_URL, f"opencitadel:{RUN_ID}:activity:0:model:0")

    class Views:
        async def list_steps(self, scope, run_id, *, filters, limit):
            return SimpleNamespace(items=[SimpleNamespace(parent_step_id="model-step")])

        async def get_step_cut(self, scope, run_id, step_id):
            return SimpleNamespace(
                at="cut", step=SimpleNamespace(step_id=step_id, activity_id=parent_activity)
            )

    class Source:
        views = Views()

        async def complete(self, scope, run_id, step_id, at, kind):
            calls = [{"id": CALL_ID, "function": {"name": CODE_EXECUTE_TOOL_NAME}}]
            return {"message": {"tool_calls": calls}}, False, uuid4()

    return ReplayRuntime(Authority(), Objects(), lambda authorization: Source())


def _request() -> ActivityRequest:
    activity_id = uuid5(NAMESPACE_URL, f"opencitadel:{RUN_ID}:activity:0:tool:0:0:{CALL_ID}")
    return ActivityRequest(
        activity_id=activity_id,
        activity_type="tool.call",
        aggregate_type="run",
        aggregate_id=str(RUN_ID),
        generation=0,
        timeout_at=datetime(2026, 12, 3, tzinfo=UTC),
        input_ref="execution/inputs/run/input",
        input_digest="a" * 64,
        input_payload={
            "round": 0,
            "tool_call": {
                "call_id": CALL_ID,
                "name": CODE_EXECUTE_TOOL_NAME,
                "arguments": ARGUMENTS,
            },
            "subject": {"invocation_id": str(REPLAY_CODE_INVOCATION)},
        },
    )


class _Objects:
    def __init__(self) -> None:
        self.results: list[dict] = []

    async def load_input(self, *, key, expected_digest):
        return {"session_id": "session-1"}

    async def put_result(self, activity_id, body, *, run_id):
        self.results.append(body)
        return "result-ref"


class _NoLiveTools:
    """Any real catalog use during replay (script run or callback) is a failure."""

    def __getattr__(self, name):
        raise AssertionError(f"live tool path used during replay: {name}")


@pytest.mark.asyncio
async def test_p3_a22_replay_matches_code_invocation_id_ordinal_zero_live_callbacks() -> None:
    recorded = _recorded([_sub(0), _sub(1), _sub(2), _sub(3), _sub(4)])
    runtime = _harness(canonical(recorded))
    request = _request()
    context = SimpleNamespace(
        run=SimpleNamespace(run_id=RUN_ID, definition_manifest=None),
        activity_id=request.activity_id,
        record_citations=None,
    )
    objects = _Objects()
    handler = ToolCallActivityHandler(objects=objects, tools=_NoLiveTools(), replay=runtime)

    outcome = await handler.execute(request, context)

    assert outcome.status == "succeeded"
    content = json.loads(objects.results[0]["message"]["content"])
    subs = content["sub_invocations"]
    assert [entry["ordinal"] for entry in subs] == [0, 1, 2, 3, 4]
    for entry in subs:
        assert entry["invocation_id"] == str(
            uuid5(REPLAY_CODE_INVOCATION, f"callback:{entry['ordinal']}")
        )
        slot = code_callback_slot(REPLAY_CODE_INVOCATION, entry["ordinal"])
        assert slot == {
            "branch": "root",
            "parallel_group": str(REPLAY_CODE_INVOCATION),
            "ordinal": entry["ordinal"],
        }
    # Everything else is served exactly as recorded.
    assert [(e["tool_name"], e["args_digest"], e["result_digest"]) for e in subs] == [
        (e["tool_name"], e["args_digest"], e["result_digest"]) for e in recorded["sub_invocations"]
    ]
    assert content["data"] == recorded["data"]


@pytest.mark.asyncio
async def test_p3_replay_tolerates_gaps_from_refused_or_injected_entries() -> None:
    # Ordinals 1 and 3 were refused (or injected and refused): no recorded entry.
    recorded = _recorded([_sub(4), _sub(0), _sub(2)])
    runtime = _harness(canonical(recorded))
    request = _request()
    context = SimpleNamespace(
        run=SimpleNamespace(run_id=RUN_ID), activity_id=request.activity_id, record_citations=None
    )
    value = await runtime.tool(request, context)
    assert [entry["ordinal"] for entry in value["sub_invocations"]] == [0, 2, 4]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "subs",
    [
        [_sub(0), _sub(0)],
        [{**_sub(0), "created_at": "2026-12-03T00:00:00Z"}],
        [{**_sub(0), "ordinal": -1}],
        "not-a-list",
    ],
)
async def test_p3_replay_rejects_malformed_recorded_sub_invocations(subs) -> None:
    runtime = _harness(canonical(_recorded(subs)))
    request = _request()
    context = SimpleNamespace(
        run=SimpleNamespace(run_id=RUN_ID), activity_id=request.activity_id, record_citations=None
    )
    with pytest.raises(ReplayMismatch) as raised:
        await runtime.tool(request, context)
    assert raised.value.reason == "code_sub_invocations_invalid"


def test_p3_alignment_ignores_recorded_ids_and_client_timestamps() -> None:
    aligned = align_code_sub_invocations([_sub(1)], REPLAY_CODE_INVOCATION)
    assert aligned[0]["invocation_id"] == str(uuid5(REPLAY_CODE_INVOCATION, "callback:1"))
    assert "created_at" not in aligned[0]


async def _record(tool_result: dict):
    """Run the recording worker over a source Run with one code_execute call."""
    from contextlib import asynccontextmanager as _acm

    from app.application.evaluation.recording_worker import RecordingWorker

    contract = _contract()
    retrieval = SimpleNamespace(
        step_id="retrieval", activity_id=uuid4(), parent_step_id=None, status="completed"
    )
    model = SimpleNamespace(
        step_id="model", activity_id=uuid4(), parent_step_id=None, status="completed"
    )
    code = SimpleNamespace(
        step_id="code", activity_id=uuid4(), parent_step_id="model", status="completed"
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
            "message": {
                "tool_calls": [{"id": CALL_ID, "function": {"name": CODE_EXECUTE_TOOL_NAME}}]
            },
        },
        ("code", "input"): {
            "request": {
                "tool_call": {
                    "call_id": CALL_ID,
                    "name": CODE_EXECUTE_TOOL_NAME,
                    "arguments": ARGUMENTS,
                }
            }
        },
        ("code", "output"): {"kind": "tool", "message": {"content": json.dumps(tool_result)}},
    }
    objects: dict[str, bytes] = {}

    class Source:
        async def steps(self, *args):
            return "cut", [retrieval, model, code]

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

    @_acm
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
                {"tool": CODE_EXECUTE_TOOL_NAME, "allowed_fields": ["success", "data"]},
            ],
        },
        uuid4(),
    )
    slot = next(s for s in manifest.slots if s.tool == CODE_EXECUTE_TOOL_NAME)
    return objects[str(slot.object_id)]


@pytest.mark.asyncio
async def test_p3_record_then_replay_round_trip_keeps_sub_invocations() -> None:
    source = _recorded([_sub(0), _sub(1), _sub(2)])
    body = await _record(source)
    assert json.loads(body)["sub_invocations"] == source["sub_invocations"]

    runtime = _harness(body)
    request = _request()
    context = SimpleNamespace(
        run=SimpleNamespace(run_id=RUN_ID), activity_id=request.activity_id, record_citations=None
    )
    value = await runtime.tool(request, context)
    assert [e["ordinal"] for e in value["sub_invocations"]] == [0, 1, 2]
    assert [e["result_digest"] for e in value["sub_invocations"]] == ["d" * 64] * 3
    assert value["sub_invocations"][1]["invocation_id"] == str(
        uuid5(REPLAY_CODE_INVOCATION, "callback:1")
    )
    assert value["data"] == source["data"]


@pytest.mark.asyncio
async def test_p3_recording_rejects_malformed_sub_invocations() -> None:
    with pytest.raises(ReplayMismatch) as raised:
        await _record(_recorded([_sub(0), _sub(0)]))
    assert raised.value.reason == "code_sub_invocations_invalid"
