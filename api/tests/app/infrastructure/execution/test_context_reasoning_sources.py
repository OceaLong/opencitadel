"""Previous-round reasoning is read from the formal model result and recomputable."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.context_compiler import compile_context
from app.application.execution.context_evidence import protocol_sources
from app.application.execution.decisions.base import activity_identity
from app.domain.execution.context_models import ContextBoundary, ContextPolicy
from app.domain.execution.run import RoundBatchRecord, RunState
from app.infrastructure.execution.context_activity_sources import ContextActivitySources
from app.infrastructure.execution.context_reasoning_sources import (
    reasoning_ref,
    reasoning_source,
)
from tests.app.application.execution.test_context_compiler import PIN, PROFILE, identity_handles
from tests.app.application.execution.test_context_objects import Storage

pytestmark = pytest.mark.asyncio

SCOPE = "user:compiler-test"
BLOCK = {
    "provider": "anthropic",
    "type": "thinking",
    "thinking": "PRIVATE-CHAIN",
    "signature": "EqQBCgIYAhIM+opaque==",
}


class WholeStorage(Storage):
    async def get_bytes(self, key):
        return self.objects[key]


async def fixture(*, reasoning=(BLOCK,), rounds=True, read_bytes=65536):
    storage = WholeStorage()
    objects = ActivityObjectStore(storage)
    run_id, tool_id = uuid4(), uuid4()
    probe = RunState(run_id=run_id)
    model_id = uuid4() if rounds else activity_identity(probe, "model:0")
    body = {
        "kind": "model",
        "message": {
            "role": "assistant",
            "content": "x" * (read_bytes // 2 + 1) if read_bytes < 65536 else "",
            "tool_calls": [
                {"id": "call-a", "type": "function", "function": {"name": "f", "arguments": "{}"}}
            ],
        },
    }
    if reasoning:
        body["reasoning"] = list(reasoning)
    run = SimpleNamespace(
        run_id=run_id,
        owner_scope=SimpleNamespace(team_id=None, user_id="compiler-test"),
        definition_manifest=SimpleNamespace(context_policy=ContextPolicy(read_bytes=read_bytes)),
    )
    model_ref = await objects.put_context_result(model_id, body, run=run)
    tool_ref = await objects.put_result(
        tool_id, {"message": {"role": "tool", "tool_call_id": "call-a", "content": "ok"}}
    )
    state = RunState(
        run_id=run_id,
        requested_activities=((model_id, "model.call", 0), (tool_id, "tool.call", 0)),
        settled_activities=((model_id, "succeeded", 0), (tool_id, "succeeded", 0)),
        activity_results=((model_id, 0, model_ref, None, None), (tool_id, 0, tool_ref, None, None)),
        rounds=(
            RoundBatchRecord(
                round_index=0,
                originating_activity_id=model_id,
                call_order=(tool_id,),
                batch_digest="b" * 64,
            ),
        )
        if rounds
        else (),
    )
    return objects, storage, state, (model_id, tool_id)


async def read(objects, storage, state, round_index=0, read_bytes=65536):
    return await reasoning_source(
        objects,
        state,
        round_index=round_index,
        scope_key=SCOPE,
        epoch="1",
        read_limit=read_bytes,
        storage=storage,
    )


@pytest.mark.parametrize("rounds", [True, False])
@pytest.mark.parametrize("read_bytes", [65536, 1024])
async def test_p3_reasoning_source_binds_previous_turn_and_recomputes(rounds, read_bytes):
    objects, storage, state, (model_id, tool_id) = await fixture(
        rounds=rounds, read_bytes=read_bytes
    )
    source = await read(objects, storage, state, read_bytes=read_bytes)
    assert source.ref.source_id == f"reasoning:0:{state.run_id}"
    assert (source.ref.kind, source.protected, source.round_index) == ("reasoning", True, 0)
    assert dict(source.messages[0].reasoning[0]) == BLOCK
    assert source.original_closure[0].source_id == f"activity:{model_id}:0"
    again = await reasoning_ref(
        objects,
        state,
        source.ref,
        scope_key=SCOPE,
        epoch="1",
        read_limit=read_bytes,
        storage=storage,
        before_read=None,
    )
    assert again == source.ref

    # Assembled exactly like preparation: the blocks ride on that turn, unchanged.
    reader = ContextActivitySources(objects, storage)

    async def allow():
        return None

    evidence = [
        await reader.read(
            state,
            identity,
            0,
            scope_key=SCOPE,
            epoch="1",
            limit=read_bytes,
            before_read=allow,
        )
        for identity in (model_id, tool_id)
    ]
    out = compile_context(
        pin=PIN,
        boundary=ContextBoundary(
            scope_key=SCOPE,
            collection_id="c",
            through_position=10,
            current_input_digest="e" * 64,
        ),
        policy=ContextPolicy(read_bytes=read_bytes),
        candidates=(PROFILE,),
        sources=(*protocol_sources(evidence), source),
        current_round=1,
        handles=identity_handles((*protocol_sources(evidence), source)),
    )
    assert out.status == "ready", out.failure_code
    carried = [m for m in out.manifest.messages if m.reasoning]
    assert len(carried) == 1
    assert carried[0].tool_calls[0]["id"] == "call-a"
    assert out.manifest.reasoning_refs[0].object_ref == state.activity_results[0][2]


async def test_p3_no_reasoning_and_unknown_rounds_produce_no_source():
    objects, storage, state, _ = await fixture(reasoning=())
    assert await read(objects, storage, state) is None
    objects, storage, state, _ = await fixture()
    assert await read(objects, storage, state, round_index=1) is None
    assert await read(objects, storage, state, round_index=-1) is None


async def test_p3_reasoning_handle_must_name_the_consuming_run():
    objects, storage, state, _ = await fixture()
    source = await read(objects, storage, state)
    forged = source.ref.model_copy(update={"source_id": f"reasoning:0:{uuid4()}"})
    with pytest.raises(ValueError, match="CONTEXT_SOURCE_HANDLE_INVALID"):
        await reasoning_ref(
            objects,
            state,
            forged,
            scope_key=SCOPE,
            epoch="1",
            read_limit=65536,
            storage=storage,
            before_read=None,
        )


async def test_p3_thinking_continuation_fails_only_when_recorded_reasoning_is_lost():
    from app.infrastructure.execution.context_reasoning_sources import previous_round_reasoning

    kwargs = {"scope_key": SCOPE, "epoch": "1", "read_limit": 65536}
    objects, storage, state, _ = await fixture()
    found = await previous_round_reasoning(
        objects, state, current_round=1, storage=storage, **kwargs
    )
    assert found.round_index == 0
    # Adaptive thinking may produce no block: that turn continues without one.
    plain_objects, plain_storage, plain, _ = await fixture(reasoning=())
    assert (
        await previous_round_reasoning(
            plain_objects, plain, current_round=1, storage=plain_storage, **kwargs
        )
        is None
    )
    assert (
        await previous_round_reasoning(
            plain_objects,
            plain.model_copy(update={"retry_generation": 1}),
            current_round=1,
            storage=plain_storage,
            **kwargs,
        )
        is None
    )
    # Recorded reasoning the consuming generation can no longer resolve fails closed.
    with pytest.raises(ValueError, match=r"^CONTEXT_REASONING_MISSING$"):
        await previous_round_reasoning(
            objects,
            state.model_copy(update={"retry_generation": 1}),
            current_round=1,
            storage=storage,
            **kwargs,
        )
    # A round that never ran has nothing to continue.
    assert (
        await previous_round_reasoning(objects, state, current_round=2, storage=storage, **kwargs)
        is None
    )
