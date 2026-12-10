"""model.call keeps provider reasoning private and verbatim for the next round."""

import json

import pytest

from app.application.execution.activities.model_call import _reasoning_result
from app.domain.runtime_policy import ExecutionPolicy
from app.domain.runtime_policy.execution import AgentExecutionPolicy
from tests.app.application.execution.test_conversation_activities import request
from tests.app.application.execution.test_model_text_stream import setup

SIGNATURE = "EqQBCgIYAhIM1gbcDa9GJwZA2b3hGgxBdjrkzLoky3dl1pkiMOYds+==/opaque"
BLOCK = {
    "provider": "anthropic",
    "type": "thinking",
    "thinking": "PRIVATE-CHAIN",
    "signature": SIGNATURE,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("summary", [False, True])
async def test_p3_stream_captures_reasoning_blocks_without_publishing_them(summary):
    policy = ExecutionPolicy(agent=AgentExecutionPolicy(stream_reasoning_summary=summary))
    chunks = [
        {"reasoning_content": "PRIVATE-CHAIN"},
        {"content": "答案"},
        {"finish_reason": "stop", "reasoning_blocks": [BLOCK]},
        {"usage": {"prompt_tokens": 1, "completion_tokens": 1}},
    ]
    handler, context, objects, client, _usage, reports = setup(
        chunks, family="agent", policy=policy
    )
    response = await handler._stream_response(
        client, [{"role": "user", "content": "q"}], tools=None, context=context, allow_tools=False
    )
    assert response["reasoning_blocks"] == [BLOCK]
    published = json.dumps([r.model_dump(mode="json") for r in reports], ensure_ascii=False)
    assert SIGNATURE not in published
    # Only the existing summary policy may show reasoning text, never the blocks.
    assert ("PRIVATE-CHAIN" in published) is summary

    # A plain (non-context) Run never records reasoning in its result object.
    handler, context, objects, _client, _usage, reports = setup(
        chunks, family="agent", policy=policy
    )
    assert (await handler.execute(request("model.call"), context)).status == "succeeded"
    assert "reasoning" not in objects.written[0][1]
    assert SIGNATURE not in json.dumps(objects.written[0][1])


@pytest.mark.asyncio
async def test_p3_stream_reset_discards_partial_reasoning():
    chunks = [
        {"content": "a"},
        {"stream_reset": True},
        {"content": "b"},
        {"finish_reason": "stop"},
    ]
    handler, context, _objects, client, _usage, _reports = setup(chunks, family="agent")
    response = await handler._stream_response(
        client, [{"role": "user", "content": "q"}], tools=None, context=context, allow_tools=False
    )
    assert "reasoning_blocks" not in response
    duplicate = [
        {"finish_reason": "stop", "reasoning_blocks": [BLOCK]},
        {"reasoning_blocks": [BLOCK]},
    ]
    handler, context, _objects, client, _usage, _reports = setup(duplicate, family="agent")
    with pytest.raises(ValueError, match="reasoning"):
        await handler._stream_response(
            client,
            [{"role": "user", "content": "q"}],
            tools=None,
            context=context,
            allow_tools=False,
        )


def test_p3_reasoning_result_shape_is_closed_and_single_provider():
    item = {"provider": "openai", "type": "reasoning", "id": "rs_1", "encrypted_content": "gA=="}
    assert _reasoning_result(None) == []
    assert _reasoning_result([]) == []
    assert _reasoning_result([BLOCK]) == [BLOCK]
    assert _reasoning_result([item]) == [item]
    assert _reasoning_result([BLOCK, item]) is None
    assert _reasoning_result([{**BLOCK, "signature": ""}]) is None
    assert _reasoning_result([{**BLOCK, "extra": 1}]) is None
    assert _reasoning_result("text") is None
    assert _reasoning_result([BLOCK] * 65) is None


def test_p3_public_content_never_carries_reasoning_blocks():
    from app.application.execution.content_sanitization import (
        sanitize_content,
        without_private_reasoning,
    )
    from app.application.services.execution_usage_service import request_snapshot
    from app.domain.execution.context_models import ContextMessage

    result = {"kind": "model", "message": {"role": "assistant", "content": "答案"}}
    stored = {**result, "reasoning": [BLOCK]}
    manifest_message = ContextMessage(role="assistant", content="", reasoning=(BLOCK,)).model_dump(
        mode="json"
    )
    prepared = {
        "kind": "context_prepare",
        "compilation": {"status": "ready", "manifest": {"messages": [manifest_message]}},
    }
    for value in (stored, prepared):
        published = json.dumps(sanitize_content(without_private_reasoning(value)))
        assert SIGNATURE not in published
        assert "PRIVATE-CHAIN" not in published
    # Results without reasoning publish exactly as before; the shared secret-key
    # filter is unchanged, so a tool argument named "reasoning" stays visible.
    assert without_private_reasoning(result) == result
    assert sanitize_content({"arguments": {"reasoning": "why"}}) == {
        "arguments": {"reasoning": "why"}
    }
    tool_result = {"kind": "tool", "reasoning": "kept"}
    assert without_private_reasoning(tool_result) == tool_result

    # Dispatch evidence: thinking blocks / encrypted items become digest refs.
    anthropic = {
        "model": "m",
        "max_tokens": 4096,
        "thinking": {"type": "enabled", "budget_tokens": 2048},
        "messages": [
            {"role": "user", "content": "q"},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "SECRET THOUGHT", "signature": "SIG123"},
                    {"type": "redacted_thinking", "data": "REDACTED-DATA"},
                    {"type": "tool_use", "id": "c", "name": "f", "input": {}},
                ],
            },
        ],
    }
    openai = {
        "model": "m",
        "messages": [
            {
                "role": "assistant",
                "content": "",
                "reasoning": [{"type": "reasoning", "id": "rs_1", "encrypted_content": "ENC-XYZ"}],
            }
        ],
    }
    for payload in (anthropic, openai):
        snapshot = request_snapshot(payload)
        published = json.dumps(snapshot)
        for secret in ("SECRET THOUGHT", "SIG123", "REDACTED-DATA", "ENC-XYZ"):
            assert secret not in published
        assert snapshot["redacted"] is True
    parts = request_snapshot(anthropic)["request"]["messages"][1]["content"]
    assert [part["type"] for part in parts] == ["thinking", "redacted_thinking", "tool_use"]
    assert all(len(part["reasoning_ref"]) == 64 for part in parts[:2])
    assert request_snapshot(anthropic)["inference"]["thinking"] == {"budget_tokens": 2048}
    plain = {"model": "m", "messages": [{"role": "user", "content": "q"}]}
    assert request_snapshot(plain)["request"] == plain


@pytest.mark.asyncio
async def test_p3_anthropic_thinking_is_never_published_even_with_summary_policy():
    import httpx

    from app.domain.models.inference import InferenceProvider
    from app.infrastructure.external.llm.anthropic_llm import AnthropicLLM
    from tests.app.infrastructure.external.llm.inference_model_factory import (
        resolved_chat_model,
    )

    events = [
        {"type": "message_start", "message": {"model": "m", "usage": {"input_tokens": 3}}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": "", "signature": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "PRIVATE-CHAIN"},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": SIGNATURE},
        },
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "text_delta", "text": "答案"},
        },
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {}},
    ]
    body = "".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events).encode()
    llm = AnthropicLLM(
        resolved_chat_model(provider=InferenceProvider.ANTHROPIC, base_url="https://x.test")
    )
    await llm._client.aclose()
    llm._client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, content=body, headers={"content-type": "text/event-stream"}
            )
        )
    )
    policy = ExecutionPolicy(agent=AgentExecutionPolicy(stream_reasoning_summary=True))
    handler, context, _objects, _client, _usage, reports = setup(
        client=llm, family="agent", policy=policy
    )
    assert (await handler.execute(request("model.call"), context)).status == "succeeded"
    published = json.dumps([r.model_dump(mode="json") for r in reports], ensure_ascii=False)
    assert "PRIVATE-CHAIN" not in published
    assert SIGNATURE not in published
    assert all(r.phase != "reasoning_summary" for r in reports)
    assert "答案" in published
