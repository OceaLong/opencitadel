"""P3-A11 end to end: thinking on, passthrough declared, two tool-backfill rounds.

The chain is the production one minus the database guards: the real Anthropic
adapter over a fake transport, model.call's reasoning capture, preparation's
round sources and reasoning source, and the context compiler.
"""

import json
from uuid import uuid4

import httpx
import pytest

from app.application.execution.activities.model_call import _reasoning_result
from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.context_compiler import compile_context
from app.application.execution.context_evidence import protocol_sources
from app.domain.execution.context_models import (
    ContextBoundary,
    ContextMessage,
    ContextPolicy,
    ContextSource,
    ContextSourceRef,
    context_digest,
)
from app.domain.execution.run import RoundBatchRecord, RunState
from app.domain.models.inference import InferenceCapabilities, InferenceProvider
from app.infrastructure.execution.context_activity_sources import ContextActivitySources
from app.infrastructure.execution.context_reasoning_sources import reasoning_source
from app.infrastructure.external.llm.anthropic_llm import AnthropicLLM
from tests.app.application.execution.test_context_compiler import PIN, PROFILE, identity_handles
from tests.app.application.execution.test_context_objects import Storage
from tests.app.infrastructure.external.llm.inference_model_factory import resolved_chat_model

pytestmark = pytest.mark.asyncio

SCOPE = "user:compiler-test"
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup",
            "description": "Look up",
            "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
        },
    }
]


def signature(round_index):
    return f"SIG-ROUND-{round_index}-opaque=="


def answer(round_index):
    if round_index == 2:
        content = [{"type": "text", "text": "final answer"}]
        stop = "end_turn"
    else:
        content = [
            {
                "type": "thinking",
                "thinking": f"PRIVATE-{round_index}",
                "signature": signature(round_index),
            },
            {
                "type": "tool_use",
                "id": f"call-{round_index}",
                "name": "lookup",
                "input": {"q": "x"},
            },
        ]
        stop = "tool_use"
    return {
        "model": "m",
        "content": content,
        "stop_reason": stop,
        "usage": {"input_tokens": 3, "output_tokens": 4},
    }


class WholeStorage(Storage):
    async def get_bytes(self, key):
        return self.objects[key]


async def allow():
    return None


async def test_p3_a11_two_rounds_replay_reasoning_only_within_the_next_round():
    sent = []

    def handle(request):
        body = json.loads(request.content)
        sent.append(body)
        return httpx.Response(200, json=answer(len(sent) - 1))

    model = resolved_chat_model(
        provider=InferenceProvider.ANTHROPIC,
        base_url="https://x.test",
        max_output_tokens=4096,
        capabilities=InferenceCapabilities(reasoning_passthrough=True),
    )
    model.model.settings = model.model.settings.model_copy(
        update={"thinking_mode": "budget", "thinking_budget_tokens": 2048}
    )
    llm = AnthropicLLM(model, thinking_enabled=True)
    await llm._client.aclose()
    llm._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))

    storage = WholeStorage()
    objects = ActivityObjectStore(storage)
    run_id = uuid4()
    prompt = ContextMessage(role="user", content="Investigate x.")
    boundary = ContextBoundary(
        scope_key=SCOPE,
        collection_id="c",
        through_position=10,
        current_input_digest=context_digest([prompt.model_dump(mode="json")]),
    )
    platform_message = ContextMessage(role="system", content="Platform rules. " + "p" * 2000)

    def fixed(identity, kind, message, *, current=False):
        digest = context_digest([message.model_dump(mode="json")])
        return ContextSource(
            ref=ContextSourceRef(
                source_id=f"{identity}:{run_id}",
                scope_key=SCOPE,
                run_id=run_id,
                kind=kind,
                digest=digest,
                formal_position=0,
                authorization_epoch="1",
            ),
            messages=(message,),
            protected=True,
            current_task=current,
        )

    requested, settled, results, rounds = [], [], [], []

    def state():
        return RunState(
            run_id=run_id,
            requested_activities=tuple(requested),
            settled_activities=tuple(settled),
            activity_results=tuple(results),
            rounds=tuple(rounds),
        )

    async def prepare(current_round, policy=None):
        current = state()
        reader = ContextActivitySources(objects, storage)
        evidence = [
            await reader.read(
                current, item[0], 0, scope_key=SCOPE, epoch="1", limit=65536, before_read=allow
            )
            for item in results
        ]
        sources = [
            fixed("platform", "platform", platform_message),
            fixed("input", "user", prompt, current=True),
            *protocol_sources(evidence),
        ]
        if current_round:
            reasoning = await reasoning_source(
                objects,
                current,
                round_index=current_round - 1,
                scope_key=SCOPE,
                epoch="1",
                read_limit=65536,
                storage=storage,
            )
            sources.append(reasoning)
        return compile_context(
            pin=PIN,
            boundary=boundary,
            policy=policy or ContextPolicy(),
            candidates=(PROFILE,),
            sources=sources,
            current_round=current_round,
            handles=identity_handles(sources),
        )

    for round_index in range(3):
        compiled = await prepare(round_index)
        assert compiled.status == "ready", compiled.failure_code
        response = await llm.invoke(
            [message.wire() for message in compiled.manifest.messages], tools=TOOLS
        )
        if round_index == 2:
            assert response["content"] == "final answer"
            break
        # model.call: thinking-enabled prepared turns keep the blocks verbatim.
        reasoning = _reasoning_result(response.get("reasoning_blocks"))
        assert reasoning == [
            {
                "provider": "anthropic",
                "type": "thinking",
                "thinking": f"PRIVATE-{round_index}",
                "signature": signature(round_index),
            }
        ]
        model_id, tool_id = uuid4(), uuid4()
        model_ref = await objects.put_result(
            model_id,
            {
                "kind": "model",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": response["tool_calls"],
                },
                "reasoning": reasoning,
            },
        )
        tool_ref = await objects.put_result(
            tool_id,
            {
                "message": {
                    "role": "tool",
                    "tool_call_id": f"call-{round_index}",
                    "content": f"result {round_index} " + "r" * (1500 if round_index == 0 else 10),
                }
            },
        )
        requested += [(model_id, "model.call", 0), (tool_id, "tool.call", 0)]
        settled += [(model_id, "succeeded", 0), (tool_id, "succeeded", 0)]
        results += [(model_id, 0, model_ref, None, None), (tool_id, 0, tool_ref, None, None)]
        rounds.append(
            RoundBatchRecord(
                round_index=round_index,
                originating_activity_id=model_id,
                call_order=(tool_id,),
                batch_digest="b" * 64,
            )
        )

    def signatures(body):
        text = json.dumps(body)
        return [index for index in range(2) if signature(index) in text]

    # Round 0 has no prior reasoning; each later request replays only the
    # immediately preceding round's signed block, verbatim and on its own turn.
    assert [signatures(body) for body in sent] == [[], [0], [1]]
    replayed = [m for m in sent[2]["messages"] if m["role"] == "assistant"]
    assert "thinking" not in json.dumps(replayed[0]["content"])
    assert replayed[1]["content"][0] == {
        "type": "thinking",
        "thinking": "PRIVATE-1",
        "signature": signature(1),
    }
    assert all(body["thinking"] == {"type": "enabled", "budget_tokens": 2048} for body in sent)
    assert all("temperature" not in body for body in sent)

    # Under compaction pressure the summary input never carries reasoning, and
    # a checkpoint (built only from summarized closures) cannot contain it.
    tight = await prepare(2, policy=ContextPolicy(recent_units=1, max_input_tokens=4000))
    assert tight.status == "needs_compaction", tight.failure_code
    chunks = tight.compaction.chunks
    assert [ref.kind for chunk in chunks for ref in chunk.sources] == ["assistant", "tool"]
    for chunk in chunks:
        body = json.dumps(chunk.model_dump(mode="json"))
        assert signature(0) not in body
        assert signature(1) not in body
        assert "PRIVATE-" not in body
