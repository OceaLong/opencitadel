"""Model-visible context is Run-independent: a replayed Run sends identical bytes.

Two Runs of one definition with the same inputs differ in run id, retry
generation, owner scope and every Activity id derived from them. Their model
requests (Anthropic and OpenAI wires) and summary requests must still match
byte for byte, or a recorded cassette can never be replayed.
"""

import asyncio
import json
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest

from app.application.execution import activity_types
from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.context_compiler import compile_context
from app.application.execution.context_evidence import protocol_sources
from app.application.execution.context_handles import ContextHandles
from app.application.execution.context_objects import ContextObjectStore
from app.application.execution.context_obligations import effect_note
from app.application.execution.context_read_source import ContextReadSource
from app.application.execution.decisions.base import activity_identity
from app.domain.execution.context_models import (
    ContextBoundary,
    ContextMessage,
    ContextPolicy,
    ContextSource,
    ContextSourceRef,
    context_digest,
)
from app.domain.execution.context_summary import ContextSummary
from app.domain.execution.effect import EffectOperationSpec, EffectState
from app.domain.execution.run import RoundBatchRecord
from app.infrastructure.execution.context_activity_sources import ContextActivitySources
from app.infrastructure.execution.context_round_results import round_result_sources
from app.infrastructure.external.llm.anthropic_wire import convert_messages, convert_tools
from app.infrastructure.external.llm.openai_llm import openai_wire_messages
from tests.app.application.execution.test_context_compiler import PIN, PROFILE
from tests.app.application.execution.test_context_objects import Storage

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup",
            "description": "Look up one fact.",
            "parameters": {"type": "object", "properties": {"item": {"type": "integer"}}},
        },
    }
]
INPUT_DIGEST = "e" * 64
KEYS = (
    ("retrieval:0", activity_types.RETRIEVAL_SEARCH),
    ("model:0", activity_types.MODEL_CALL),
    ("tool:0:0:call-0", activity_types.TOOL_CALL),
    ("context:compact:1:0", activity_types.CONTEXT_COMPACT),
    ("model:1", activity_types.MODEL_CALL),
    ("tool:1:0:call-1", activity_types.TOOL_CALL),
)


def call(identity, item):
    return {
        "id": identity,
        "type": "function",
        "function": {"name": "lookup", "arguments": json.dumps({"item": item})},
    }


async def run_world(scope_key, generation):
    """One Run's sources, built by the real producers from its formal state."""
    run = uuid4()
    planner = SimpleNamespace(run_id=run, retry_generation=generation)
    ids = {key: activity_identity(planner, key) for key, _ in KEYS}
    storage = Storage()
    objects = ActivityObjectStore(storage)
    # Round 0 declared two calls; the reviewer declined the second, so it was
    # never requested and only its typed placeholder reaches the model.
    declined = activity_identity(planner, "tool:0:1:call-0b")
    # A large retrieval result is indexed: a non-tool excerpt and read hint.
    retrieval, _retrieval_index = await ContextObjectStore(storage).put_result(
        run_id=run,
        activity_id=ids["retrieval:0"],
        scope_key=scope_key,
        payload={
            "kind": "retrieval",
            "message": {
                "role": "user",
                "content": json.dumps({"query": "fact", "sources": [{"content": "K-17 " * 3000}]}),
            },
        },
    )
    results = {
        "retrieval:0": retrieval,
        "model:0": await objects.put_result(
            ids["model:0"],
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [call("call-0", 0), call("call-0b", 2)],
                }
            },
        ),
        "tool:0:0:call-0": await objects.put_result(
            ids["tool:0:0:call-0"],
            {"message": {"role": "tool", "tool_call_id": "call-0", "content": "small result"}},
        ),
        "context:compact:1:0": f"execution/results/{ids['context:compact:1:0']}/{'d' * 64}.json",
        "model:1": await objects.put_result(
            ids["model:1"],
            {"message": {"role": "assistant", "content": "", "tool_calls": [call("call-1", 1)]}},
        ),
    }
    # A large tool result is indexed: the model sees an excerpt and a read hint.
    results["tool:1:0:call-1"], _index = await ContextObjectStore(storage).put_result(
        run_id=run,
        activity_id=ids["tool:1:0:call-1"],
        scope_key=scope_key,
        payload={
            "kind": "tool",
            "message": {
                "role": "tool",
                "tool_call_id": "call-1",
                "content": json.dumps({"success": True, "data": "row " * 6000}),
            },
        },
    )
    operation = uuid5(ids["tool:1:0:call-1"], "call-1")
    approval = uuid5(run, "approval:declined")
    state = SimpleNamespace(
        run_id=run,
        retry_generation=generation,
        # Formal stream versions differ too (e.g. a retry's events).
        stream_version=40 + 7 * generation,
        # As RunState keeps them: sorted by (run-derived) id, not request order.
        requested_activities=tuple(
            sorted(((ids[key], kind, generation) for key, kind in KEYS), key=lambda i: str(i[0]))
        ),
        settled_activities=tuple(
            sorted(
                ((ids[key], "succeeded", generation) for key, _ in KEYS), key=lambda i: str(i[0])
            )
        ),
        activity_results=tuple((ids[key], generation, results[key], None, None) for key, _ in KEYS),
        rounds=(
            RoundBatchRecord(
                round_index=0,
                originating_activity_id=ids["model:0"],
                call_order=(ids["tool:0:0:call-0"], declined),
                batch_digest=context_digest({"round": 0, "run": str(run)}),
            ),
            RoundBatchRecord(
                round_index=1,
                originating_activity_id=ids["model:1"],
                call_order=(ids["tool:1:0:call-1"],),
                batch_digest=context_digest({"round": 1, "run": str(run)}),
            ),
        ),
        tool_intent_refreshes=(),
        activity_failure_codes=(),
        approval_subjects=((approval, declined, "d" * 64),),
        approval_decisions=((approval, "declined_with_feedback", "Not this order."),),
        effect_operations=(
            EffectState(
                spec=EffectOperationSpec(
                    operation_id=operation,
                    invocation_id=operation,
                    run_id=run,
                    activity_id=ids["tool:1:0:call-1"],
                    generation=generation,
                    provider_identity="fixture",
                    provider_locator={
                        "connector_id": str(uuid4()),
                        "tool_name": "lookup",
                        "tool_call_id": "call-1",
                    },
                    contract_digest="a" * 64,
                    arguments_digest="b" * 64,
                    target_digest="c" * 64,
                    idempotency_key=f"inv:{operation}",
                    capability="manual_only",
                ),
                state="pending",
                receipt_ids=(uuid5(NAMESPACE_URL, f"receipt:{run}"),),
            ),
        ),
    )

    async def allow():
        return None

    # As preparation does: non-round Activities, then each round's results in
    # declared order (with placeholders), assembled into protocol units.
    reader = ContextActivitySources(objects, storage)
    evidence = [
        await reader.read(
            state,
            ids[key],
            generation,
            scope_key=scope_key,
            epoch=f"epoch-{run}",
            limit=65536,
            before_read=allow,
        )
        for key, kind in KEYS
        if kind in {activity_types.RETRIEVAL_SEARCH, activity_types.MODEL_CALL}
    ]
    for record in state.rounds:
        evidence.extend(
            await round_result_sources(
                objects,
                state,
                round_index=record.round_index,
                scope_key=scope_key,
                epoch=f"epoch-{run}",
                read_limit=65536,
                storage=storage,
                before_read=allow,
            )
        )
    knowledge, round_0, round_1 = protocol_sources(evidence)

    def fixed(identity, kind, content, *, current=False):
        message = ContextMessage(role="system" if kind == "platform" else "user", content=content)
        digest = context_digest([message.model_dump(mode="json")])
        return ContextSource(
            ref=ContextSourceRef(
                source_id=f"{identity}:{run}",
                scope_key=scope_key,
                run_id=run,
                kind=kind,
                digest=INPUT_DIGEST if current else digest,
                formal_position=0,
                authorization_epoch=f"epoch-{run}",
            ),
            messages=(message,),
            messages_digest=digest,
            protected=True,
            current_task=current,
        )

    closure = (round_0.ref, *round_0.original_closure)
    stored = ContextMessage(
        role="user",
        content=ContextSummary(
            # The kept summary names internal sources and its (Run-bound) chunk.
            chunk_digest=context_digest({"run": str(run)}),
            facts=[
                {
                    "kind": "fact",
                    "text": "Round 0 looked up item 0: small result.",
                    "source_ids": [ref.source_id for ref in closure],
                }
            ],
        ).model_dump_json(),
    )
    summary = ContextSource(
        ref=ContextSourceRef(
            source_id=f"summary:{ids['context:compact:1:0']}:{generation}",
            scope_key=scope_key,
            run_id=run,
            kind="summary",
            digest="d" * 64,
            formal_position=0,
            local_sequence=max(ref.local_sequence for ref in closure),
            authorization_epoch=f"epoch-{run}",
        ),
        messages=(stored,),
        messages_digest=context_digest([stored.model_dump(mode="json")]),
        original_closure=closure,
    )
    note = effect_note(state, None, scope_key=scope_key, epoch=f"epoch-{run}")
    return SimpleNamespace(
        run=run,
        state=state,
        ids=ids,
        storage=storage,
        boundary=ContextBoundary(
            scope_key=scope_key,
            collection_id=str(run),
            through_position=0,
            current_input_digest=INPUT_DIGEST,
            current_run_id=run,
        ),
        platform=fixed("platform", "platform", "Platform rules."),
        task=fixed("input", "user", "Look up item 1.", current=True),
        knowledge=knowledge,
        round_0=round_0,
        round_1=round_1,
        summary=summary,
        note=note,
    )


def compiled(world, sources, policy=None):
    refs = [ref for source in sources for ref in (source.ref, *source.original_closure)]
    out = compile_context(
        pin=PIN,
        boundary=world.boundary,
        policy=policy or ContextPolicy(),
        candidates=(PROFILE,),
        sources=sources,
        tools=TOOLS,
        tool_contract_digests=("f" * 64,),
        handles=ContextHandles(world.state).table(refs),
    )
    assert out.status != "failed", out.failure_code
    return out


def wires(manifest):
    messages = [message.wire() for message in manifest.messages]
    system, converted = convert_messages(messages)
    anthropic = {"system": system, "messages": converted, "tools": convert_tools(TOOLS)}
    return (
        json.dumps(anthropic, ensure_ascii=False, sort_keys=True).encode(),
        json.dumps(openai_wire_messages(messages), ensure_ascii=False, sort_keys=True).encode(),
    )


def private_identities(world):
    return {str(world.run), *(str(identity) for identity in world.ids.values())}


def test_two_runs_with_the_same_inputs_send_byte_identical_requests():
    first = asyncio.run(run_world("user:alice", 0))
    second = asyncio.run(run_world("team:other-team", 1))
    requests = []
    for world in (first, second):
        out = compiled(
            world,
            [
                world.platform,
                world.task,
                world.knowledge,
                world.round_0,
                world.summary,
                world.round_1,
                world.note,
            ],
        )
        assert out.status == "ready"
        requests.append(wires(out.manifest))
        text = b"".join(requests[-1]).decode()
        for identity in private_identities(world):
            assert identity not in text
        assert world.boundary.scope_key not in text
    assert requests[0] == requests[1]
    anthropic = json.loads(requests[0][0])
    contents = json.dumps(anthropic["messages"], ensure_ascii=False)
    # Knowledge evidence, the summary (facts by handle, no chunk digest), the
    # truncated tool result's read hint and the effect note all use handles.
    assert "Evidence (knowledge; source retrieval:0)" in contents
    assert "Evidence (summary; source summary:0)" in contents
    # Round 0's facts name both declared calls, the declined one by position.
    assert '\\"source_ids\\":[\\"model:0\\",\\"tool:0.0\\",\\"tool:0.1\\"]' in contents
    assert "chunk_digest" not in contents
    assert '\\"source_id\\": \\"tool:1.0\\"' in contents
    assert "[Excerpt; read_source retrieval:0 for remaining original bytes.]" in contents
    assert '\\"operation\\":\\"tool:1.0#0\\"' in contents
    assert "connector_id" not in contents


def test_two_runs_send_byte_identical_summary_requests():
    first = asyncio.run(run_world("user:alice", 0))
    second = asyncio.run(run_world("team:other-team", 3))
    chunks = []
    for world in (first, second):
        out = compiled(
            world,
            [world.platform, world.task, world.knowledge, world.round_0, world.round_1, world.note],
            policy=ContextPolicy(recent_units=1, selected_sources=4),
        )
        assert out.status == "needs_compaction"
        messages = [m.wire() for chunk in out.compaction.chunks for m in chunk.messages]
        body = json.dumps(messages, ensure_ascii=False, sort_keys=True)
        for identity in private_identities(world):
            assert identity not in body
        chunks.append(body.encode())
    assert chunks[0] == chunks[1]
    assert "Source identities for the following evidence: retrieval:0" in chunks[0].decode()
    assert "Source identities for the following evidence: model:0" in chunks[0].decode()


def test_read_source_resolves_a_handle_only_within_its_own_manifest():
    world = asyncio.run(run_world("user:alice", 0))
    other = asyncio.run(run_world("user:alice", 0))
    manifest = compiled(
        world, [world.platform, world.task, world.knowledge, world.round_1, world.note]
    ).manifest
    tool = next(ref for ref in manifest.original_closure if ref.kind == "tool")
    assert manifest.resolve_handle("tool:1.0") == tool
    reads = []

    class Reader:
        async def read_source_span(self, value, source, *, offset, limit):
            reads.append((value, source))
            return "row ", None, 4

    class Validator:
        async def validate(self, boundary, refs):
            assert boundary == world.boundary

    pages = ContextReadSource(reader=Reader(), validator=Validator(), signing_secret="s")
    page = asyncio.run(pages.read(manifest, source_id="tool:1.0"))
    assert page.source_id == "tool:1.0"
    assert reads == [(manifest, tool)]
    # An internal id, an unknown handle, a summary-only name or another Run's
    # id never resolves; nothing is read.
    for name in (tool.source_id, "tool:9", "summary:0", f"activity:{other.ids['model:1']}:0"):
        with pytest.raises(ValueError, match=r"^CONTEXT_SOURCE_UNAVAILABLE$"):
            asyncio.run(pages.read(manifest, source_id=name))
    assert len(reads) == 1
