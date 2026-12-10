"""Anthropic wire order: one user turn per round's results, alternating roles, user first."""

import json
from itertools import pairwise
from uuid import uuid4

import httpx
import pytest

from app.application.execution.context_compiler import compile_context as _compile_context
from app.domain.execution.context_models import (
    ContextBoundary,
    ContextCandidateProfile,
    ContextMessage,
    ContextPolicy,
    ContextSource,
    ContextSourceRef,
    context_digest,
)
from app.domain.execution.definition import DefinitionPin
from app.domain.models.inference import InferenceProvider
from app.infrastructure.execution.context_wire_payload import context_payload_matches
from app.infrastructure.external.llm.anthropic_llm import AnthropicLLM
from app.infrastructure.external.llm.anthropic_wire import (
    AnthropicMessageOrderError,
    convert_messages,
    convert_tools,
)
from app.infrastructure.external.llm.openai_llm import openai_wire_messages
from tests.app.application.execution.test_context_compiler import identity_handles
from tests.app.infrastructure.external.llm.inference_model_factory import resolved_chat_model


def compile_context(**kwargs):
    sources = tuple(kwargs.pop("sources"))
    return _compile_context(sources=sources, handles=identity_handles(sources), **kwargs)


def call(identity, name="lookup", item=0):
    return {
        "id": identity,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps({"item": item})},
    }


def test_one_rounds_tool_results_are_one_user_message_in_tool_use_order():
    messages = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "", "tool_calls": [call("a"), call("b"), call("c")]},
        # Results may settle in any order; the wire follows tool_use order.
        {"role": "tool", "tool_call_id": "c", "content": "rc"},
        {"role": "tool", "tool_call_id": "a", "content": "ra"},
        {"role": "tool", "tool_call_id": "b", "content": "rb"},
    ]
    _system, converted = convert_messages(messages)
    assert [m["role"] for m in converted] == ["user", "assistant", "user"]
    assert converted[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "a", "content": "ra"},
        {"type": "tool_result", "tool_use_id": "b", "content": "rb"},
        {"type": "tool_result", "tool_use_id": "c", "content": "rc"},
    ]


def test_consecutive_same_role_messages_merge_without_dropping_or_reordering_parts():
    image = {"type": "image_url", "image_url": {"url": "https://x.test/a.png"}}
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "earlier question"},
        {"role": "user", "content": "Evidence (attachment): file"},
        {"role": "user", "content": [{"type": "text", "text": "see"}, image]},
        {"role": "assistant", "content": "earlier answer"},
        {"role": "assistant", "content": "", "tool_calls": [call("a")]},
        {"role": "tool", "tool_call_id": "a", "content": "ra"},
        {"role": "user", "content": "Evidence (knowledge): later"},
    ]
    system, converted = convert_messages(messages, cache_system=False)
    assert system == "rules"
    assert converted == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "earlier question"},
                {"type": "text", "text": "Evidence (attachment): file"},
                {"type": "text", "text": "see"},
                {"type": "image", "source": {"type": "url", "url": "https://x.test/a.png"}},
            ],
        },
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "earlier answer"},
                {"type": "tool_use", "id": "a", "name": "lookup", "input": {"item": 0}},
            ],
        },
        {
            "role": "user",
            "content": [
                # Tool results lead the turn that follows their tool_use.
                {"type": "tool_result", "tool_use_id": "a", "content": "ra"},
                {"type": "text", "text": "Evidence (knowledge): later"},
            ],
        },
    ]


def test_a_single_message_per_turn_keeps_its_native_shape():
    messages = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": "next"},
    ]
    assert convert_messages(messages, cache_system=False)[1] == [
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": [{"type": "text", "text": "answer"}]},
        {"role": "user", "content": "next"},
    ]


@pytest.mark.parametrize(
    "messages",
    [
        [],
        [{"role": "system", "content": "rules"}],
        [{"role": "assistant", "content": "hello"}, {"role": "user", "content": "task"}],
        [
            {"role": "system", "content": "rules"},
            {"role": "assistant", "content": "", "tool_calls": [call("a")]},
            {"role": "tool", "tool_call_id": "a", "content": "ra"},
        ],
    ],
    ids=["empty", "system-only", "assistant-first", "tool-round-first"],
)
def test_wire_that_does_not_start_with_user_fails_closed(messages):
    with pytest.raises(AnthropicMessageOrderError, match="MODEL_MESSAGE_ORDER_INVALID"):
        convert_messages(messages)
    assert issubclass(AnthropicMessageOrderError, ValueError)
    # The permit never approves a request the adapter would refuse to send.
    assert not context_payload_matches("anthropic", {"messages": []}, messages, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_adapter_never_sends_an_invalid_order(stream):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(500)

    llm = AnthropicLLM(
        resolved_chat_model(provider=InferenceProvider.ANTHROPIC, base_url="https://x.test")
    )
    await llm._client.aclose()
    llm._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    bad = [{"role": "assistant", "content": "", "tool_calls": [call("a")]}]

    async def send():
        if stream:
            return [item async for item in llm.stream_invoke(bad)]
        return await llm.invoke(bad)

    with pytest.raises(AnthropicMessageOrderError):
        await send()
    assert seen == []


# --- Three rounds through the real compiler: the request only ever appends. ---

PIN = DefinitionPin(
    family="agent",
    definition_version=2,
    manifest_digest="a" * 64,
    planner_version="1",
    compiler_version="1",
)
PROFILE = ContextCandidateProfile(
    identity_digest="b" * 64,
    profile_digest="c" * 64,
    candidate_proof_digest="d" * 64,
    input_cap=32768,
    window=65536,
    output_cap=4096,
)
BOUNDARY = ContextBoundary(
    scope_key="user:wire-order",
    collection_id="session-wire-order",
    through_position=100,
    current_input_digest="e" * 64,
)
RUN = uuid4()
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup",
            "description": "Read one fact",
            "parameters": {"type": "object", "properties": {"item": {"type": "integer"}}},
        },
    }
]


def ref(source_id, kind, messages, *, position=0, sequence=0, digest=None):
    return ContextSourceRef(
        source_id=source_id,
        scope_key=BOUNDARY.scope_key,
        run_id=RUN,
        kind=kind,
        digest=digest or context_digest([m.model_dump(mode="json") for m in messages]),
        formal_position=position,
        local_sequence=sequence,
        authorization_epoch="1",
    )


def fixed_sources():
    platform = (ContextMessage(role="system", content="Platform rules."),)
    earlier = (ContextMessage(role="user", content="Earlier question."),)
    answer = (ContextMessage(role="assistant", content="Earlier answer."),)
    task = (ContextMessage(role="user", content="Look up two facts."),)
    return [
        ContextSource(
            ref=ref(f"platform:{RUN}", "platform", platform), messages=platform, protected=True
        ),
        ContextSource(ref=ref("formal:q", "user", earlier, position=10), messages=earlier),
        ContextSource(ref=ref("formal:a", "assistant", answer, position=11), messages=answer),
        ContextSource(
            ref=ref(f"input:{RUN}", "user", task, digest=BOUNDARY.current_input_digest),
            messages=task,
            messages_digest=context_digest([m.model_dump(mode="json") for m in task]),
            protected=True,
            current_task=True,
        ),
    ]


def round_unit(index):
    calls = (call(f"r{index}-a", item=2 * index), call(f"r{index}-b", item=2 * index + 1))
    messages = (
        ContextMessage(role="assistant", content="", tool_calls=calls),
        *(
            ContextMessage(role="tool", content=f"fact {c['id']}", tool_call_id=c["id"])
            for c in calls
        ),
    )
    return ContextSource(
        ref=ref(f"activity:{uuid4()}:0", "assistant", messages, sequence=3 * index + 1),
        messages=messages,
    )


def thinking(index):
    return {
        "provider": "anthropic",
        "type": "thinking",
        "thinking": f"private {index}",
        "signature": f"SIG-{index}==",
    }


def reasoning_source(index, unit):
    message = ContextMessage(role="assistant", content="", reasoning=(thinking(index),))
    return ContextSource(
        ref=ref(
            f"reasoning:{index}:{RUN}",
            "reasoning",
            (message,),
            sequence=unit.ref.local_sequence,
        ),
        messages=(message,),
        protected=True,
        round_index=index,
        original_closure=(unit.ref,),
    )


def request(round_index, units, *, reasoning):
    sources = [*fixed_sources(), *units[:round_index]]
    if reasoning and round_index:
        sources.append(reasoning_source(round_index - 1, units[round_index - 1]))
    out = compile_context(
        pin=PIN,
        boundary=BOUNDARY,
        policy=ContextPolicy(),
        candidates=(PROFILE,),
        sources=sources,
        current_round=round_index,
    )
    assert out.status == "ready", out.failure_code
    messages = [message.wire() for message in out.manifest.messages]
    system, converted = convert_messages(messages)
    payload = {"system": system, "messages": converted, "tools": convert_tools(TOOLS)}
    # The frozen-context permit reviews exactly the adapter's transformation.
    assert context_payload_matches("anthropic", payload, messages, TOOLS)
    return payload


def turn_of(unit, *, reasoning=None):
    """The native assistant answer of one round and the user turn with its results."""
    assistant, *results = unit.messages
    blocks = [{k: v for k, v in reasoning.items() if k != "provider"}] if reasoning else []
    blocks += [
        {
            "type": "tool_use",
            "id": c["id"],
            "name": c["function"]["name"],
            "input": json.loads(c["function"]["arguments"]),
        }
        for c in assistant.tool_calls
    ]
    return [
        {"role": "assistant", "content": blocks},
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": m.tool_call_id, "content": m.content}
                for m in results
            ],
        },
    ]


def assert_valid_order(converted):
    roles = [m["role"] for m in converted]
    assert roles[0] == "user"
    assert all(a != b for a, b in pairwise(roles))


def test_three_rounds_without_reasoning_are_byte_for_byte_prefix_extensions():
    units = [round_unit(index) for index in range(2)]
    payloads = [request(r, units, reasoning=False) for r in range(3)]
    for payload in payloads:
        assert_valid_order(payload["messages"])
    # Round 0: one merged user turn (earlier question), the earlier answer, the task.
    assert [m["role"] for m in payloads[0]["messages"]] == ["user", "assistant", "user"]
    for r in (1, 2):
        before, after = payloads[r - 1], payloads[r]
        assert json.dumps(after["system"]) == json.dumps(before["system"])
        assert json.dumps(after["tools"]) == json.dumps(before["tools"])
        assert json.dumps(after["messages"]) == json.dumps(
            before["messages"] + turn_of(units[r - 1])
        )


def test_three_rounds_with_reasoning_only_extend_or_drop_a_leading_thinking_run():
    units = [round_unit(index) for index in range(2)]
    payloads = [request(r, units, reasoning=True) for r in range(3)]
    for payload in payloads:
        assert_valid_order(payload["messages"])
    # Round 1 replays round 0's block at the head of its assistant turn.
    assert payloads[1]["messages"] == payloads[0]["messages"] + turn_of(
        units[0], reasoning=thinking(0)
    )
    # Round 2: round 0's block (the oldest, a leading run) has expired; everything
    # else in round 1's request is unchanged and round 1's answer follows verbatim.
    expected = [
        *payloads[0]["messages"],
        *turn_of(units[0]),
        *turn_of(units[1], reasoning=thinking(1)),
    ]
    assert payloads[2]["messages"] == expected
    assert json.dumps(payloads[2]["system"]) == json.dumps(payloads[1]["system"])
    assert json.dumps(payloads[2]["tools"]) == json.dumps(payloads[1]["tools"])


def test_openai_wire_keeps_one_tool_message_per_call():
    units = [round_unit(0)]
    out = compile_context(
        pin=PIN,
        boundary=BOUNDARY,
        policy=ContextPolicy(),
        candidates=(PROFILE,),
        sources=[*fixed_sources(), *units],
    )
    messages = openai_wire_messages([message.wire() for message in out.manifest.messages])
    assert [m["role"] for m in messages] == [
        "system",
        "user",
        "assistant",
        "user",
        "assistant",
        "tool",
        "tool",
    ]


def test_merged_assistant_turn_never_moves_a_thinking_block():
    messages = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "earlier answer"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [call("a")],
            "reasoning": [thinking(0)],
        },
        {"role": "tool", "tool_call_id": "a", "content": "ra"},
    ]
    with pytest.raises(AnthropicMessageOrderError) as raised:
        convert_messages(messages)
    assert raised.value.detail == "thinking block would not lead its turn"
    # Leading its own (unmerged) turn is fine.
    assert convert_messages([messages[0], *messages[2:]])[1][1]["content"][0]["type"] == "thinking"


def test_last_turn_must_be_user():
    messages = [{"role": "user", "content": "task"}, {"role": "assistant", "content": "prefill"}]
    with pytest.raises(AnthropicMessageOrderError) as raised:
        convert_messages(messages)
    assert raised.value.detail == "last message must be user"
    assert not context_payload_matches("anthropic", {"messages": []}, messages, [])


def test_summary_chunk_ending_with_a_history_answer_closes_with_a_user_turn():
    from app.domain.execution.context_models import SUMMARY_CLOSING

    history = []
    for index in range(60):
        role = "assistant" if index % 2 else "user"
        body = (ContextMessage(role="user", content=f"turn {index} " + "x" * 600),)
        history.append(
            ContextSource(ref=ref(f"formal:{index}", role, body, position=index + 1), messages=body)
        )
    out = compile_context(
        pin=PIN,
        boundary=BOUNDARY,
        policy=ContextPolicy(recent_units=1),
        candidates=(PROFILE,),
        sources=[*fixed_sources(), *history],
    )
    assert out.status == "needs_compaction", out.failure_code
    for chunk in out.compaction.chunks:
        assert chunk.messages[-1] == SUMMARY_CLOSING
        _system, converted = convert_messages([m.wire() for m in chunk.messages])
        assert converted[-1]["role"] == "user"
        assert converted[-1]["content"][-1]["text"] == SUMMARY_CLOSING.content


# --- The current Run's effect ledger only ever appends. ---


def effect_state(version, results, operations):
    from types import SimpleNamespace

    return SimpleNamespace(
        run_id=RUN,
        stream_version=version,
        retry_generation=0,
        activity_results=tuple((uuid4(), 0, None, None, None) for _ in range(results)),
        requested_activities=tuple((item.spec.activity_id, "tool.call", 0) for item in operations),
        effect_operations=tuple(operations),
    )


def operation(index, state, revision, receipts=()):
    from app.domain.execution.effect import EffectOperationSpec, EffectState

    spec = EffectOperationSpec(
        operation_id=f"00000000-0000-0000-0000-00000000000{index}",
        invocation_id=f"00000000-0000-0000-0000-00000000010{index}",
        run_id=RUN,
        activity_id=f"00000000-0000-0000-0000-00000000020{index}",
        generation=0,
        provider_identity="fixture",
        contract_digest="a" * 64,
        arguments_digest="b" * 64,
        target_digest="c" * 64,
        idempotency_key=f"key-{index}",
        capability="manual_only",
    )
    return EffectState(spec=spec, state=state, revision=revision, receipt_ids=tuple(receipts))


def test_effects_settling_over_three_rounds_keep_the_byte_prefix_and_signatures():
    from app.application.execution.context_obligations import effect_note

    # Activity results per round: prepare, model call, tool call. A round's
    # unit carries its model call's sequence; a note is produced at a prepare.
    units = []
    for index in range(3):
        unit = round_unit(index)
        units.append(
            unit.model_copy(
                update={"ref": unit.ref.model_copy(update={"local_sequence": 3 * index + 2})}
            )
        )
    receipt = "00000000-0000-0000-0000-000000000999"
    snapshots = [
        effect_state(5, 0, []),
        effect_state(10, 3, [operation(1, "pending", 1)]),
        effect_state(20, 6, [operation(1, "applied", 2, (receipt,)), operation(2, "pending", 1)]),
        effect_state(30, 9, [operation(1, "applied", 2, (receipt,)), operation(2, "unknown", 2)]),
    ]
    notes, previous = [], None
    for snapshot in snapshots:
        note = effect_note(snapshot, previous, scope_key=BOUNDARY.scope_key, epoch="1")
        notes.append(note)
        if note is not None:
            previous = snapshot
    assert notes[0] is None
    # Each later note carries only what changed since the one before it.
    assert '"key-1"' not in notes[1].messages[0].content
    assert notes[1].messages[0].content.count('"operation"') == 1
    assert notes[2].messages[0].content.count('"operation"') == 2
    assert notes[3].messages[0].content.count('"operation"') == 1
    assert '"state":"unknown"' in notes[3].messages[0].content

    bound = {}

    def prefix(payload, messages):
        return json.dumps(
            {
                "system": payload["system"],
                "tools": payload["tools"],
                "messages": [
                    {
                        **m,
                        "content": [b for b in m["content"] if b.get("type") != "thinking"]
                        if isinstance(m["content"], list)
                        else m["content"],
                    }
                    for m in messages
                ],
            },
            sort_keys=True,
        )

    payloads = []
    for r in range(4):
        sources = [*fixed_sources(), *units[:r], *(n for n in notes[: r + 1] if n is not None)]
        if r:
            sources.append(reasoning_source(r - 1, units[r - 1]))
        out = compile_context(
            pin=PIN,
            boundary=BOUNDARY,
            policy=ContextPolicy(),
            candidates=(PROFILE,),
            sources=sources,
            current_round=r,
        )
        assert out.status == "ready", out.failure_code
        messages = [message.wire() for message in out.manifest.messages]
        system, converted = convert_messages(messages)
        payload = {"system": system, "messages": converted, "tools": convert_tools(TOOLS)}
        assert context_payload_matches("anthropic", payload, messages, TOOLS)
        assert_valid_order(converted)
        # Provider check: a replayed signature's prefix is exactly what produced it.
        for position, message in enumerate(converted):
            for block in message["content"] if isinstance(message["content"], list) else ():
                if block.get("type") == "thinking":
                    assert bound[block["signature"]] == prefix(payload, converted[:position])
        if r < 3:
            bound[thinking(r)["signature"]] = prefix(payload, converted)
        payloads.append(payload)
    for before, after in pairwise(payloads):
        grown = len(before["messages"])
        assert prefix(after, after["messages"][:grown]) == prefix(before, before["messages"])
        assert [m["role"] for m in after["messages"][grown:]] == ["assistant", "user"]
    # Without thinking the requests are byte-for-byte prefix extensions.
    plain = []
    for r in range(4):
        sources = [*fixed_sources(), *units[:r], *(n for n in notes[: r + 1] if n is not None)]
        out = compile_context(
            pin=PIN,
            boundary=BOUNDARY,
            policy=ContextPolicy(),
            candidates=(PROFILE,),
            sources=sources,
        )
        plain.append(convert_messages([m.wire() for m in out.manifest.messages])[1])
    for before, after in pairwise(plain):
        assert json.dumps(after[: len(before)]) == json.dumps(before)
