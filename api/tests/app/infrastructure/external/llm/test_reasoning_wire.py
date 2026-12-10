"""Provider reasoning blocks: captured verbatim, restored natively, covered by wire checks."""

import hashlib
import json

import httpx
import openai
import pytest

from app.domain.errors import ServerRequestsError
from app.domain.execution.context_models import ContextMessage
from app.domain.execution.serialization import canonical_json_bytes
from app.domain.models.inference import InferenceCapabilities, InferenceProvider
from app.infrastructure.execution.context_wire_payload import context_payload_matches
from app.infrastructure.external.llm.anthropic_llm import AnthropicLLM
from app.infrastructure.external.llm.anthropic_wire import convert_messages, convert_tools
from app.infrastructure.external.llm.openai_llm import OpenAILLM, openai_wire_messages
from tests.app.infrastructure.external.llm.inference_model_factory import resolved_chat_model

SIGNATURE = "EqQBCgIYAhIM1gbcDa9GJwZA2b3hGgxBdjrkzLoky3dl1pkiMOYds+==/opaque"
THINKING = {
    "provider": "anthropic",
    "type": "thinking",
    "thinking": "Let me check the files first.",
    "signature": SIGNATURE,
}
REDACTED = {"provider": "anthropic", "type": "redacted_thinking", "data": "EmwKAhgBEgy3va3pzix/LAZ"}
ITEM = {
    "provider": "openai",
    "type": "reasoning",
    "id": "rs_6820f383d7c08191846711c5df8233bc",
    "encrypted_content": "gAAAAABoIPOFtj3Kz/opaque+==",
}
CALL = {
    "id": "call_1",
    "type": "function",
    "function": {"name": "shell_exec", "arguments": '{"command": "ls"}'},
}
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "shell_exec",
            "description": "Run",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
        },
    }
]


def conversation(reasoning=()):
    return [
        ContextMessage(role="system", content="Platform rules."),
        ContextMessage(role="user", content="List files."),
        ContextMessage(
            role="assistant", content="Checking.", tool_calls=(CALL,), reasoning=tuple(reasoning)
        ),
        ContextMessage(role="tool", content="a.txt", tool_call_id="call_1"),
    ]


def wire(reasoning=()):
    return [message.wire() for message in conversation(reasoning)]


def digest(value):
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def test_p3_no_reasoning_wire_digests_are_byte_identical_to_before():
    # Pinned before reasoning support existed: recorded cassettes keep matching.
    messages = wire()
    system, converted = convert_messages(messages)
    assert (
        digest({"system": system, "messages": converted, "tools": convert_tools(TOOLS)})
        == "f6147cd1ebc9029577edda4dae18127851b7cc07f101040100515d7657fe2a48"
    )
    assert (
        digest(openai_wire_messages(messages))
        == "9fdb09f0b6a85e204b253818b231322e2fd9872450da96f847b1367729effd28"
    )
    assert digest(messages) == "9fdb09f0b6a85e204b253818b231322e2fd9872450da96f847b1367729effd28"


def test_p3_anthropic_wire_roundtrips_signature_unchanged():
    messages = wire([THINKING, REDACTED, ITEM])
    _system, converted = convert_messages(messages)
    assistant = converted[1]
    assert assistant["role"] == "assistant"
    # Native blocks first, exactly as returned; foreign-provider blocks never sent.
    assert assistant["content"][:2] == [
        {"type": "thinking", "thinking": THINKING["thinking"], "signature": SIGNATURE},
        {"type": "redacted_thinking", "data": REDACTED["data"]},
    ]
    assert [block["type"] for block in assistant["content"][2:]] == ["text", "tool_use"]
    assert "encrypted_content" not in json.dumps(converted)
    # The frozen-context permit check covers the blocks: any change is a mismatch.
    for cached in (True, False):
        system, native = convert_messages(messages, cache_system=cached)
        payload = {
            "system": system,
            "messages": native,
            "tools": convert_tools(TOOLS, cache_tools=cached),
        }
        assert context_payload_matches("anthropic", payload, messages, TOOLS)
    tampered = json.loads(json.dumps(payload))
    tampered["messages"][1]["content"][0]["signature"] = SIGNATURE[:-1]
    assert not context_payload_matches("anthropic", tampered, messages, TOOLS)
    # Dropping only some blocks edits the reviewed reasoning; dropping all of
    # them is the single documented recovery form and is reviewed as such.
    partial = json.loads(json.dumps(payload))
    partial["messages"][1]["content"] = partial["messages"][1]["content"][1:]
    assert not context_payload_matches("anthropic", partial, messages, TOOLS)
    dropped = json.loads(json.dumps(payload))
    dropped["messages"][1]["content"] = dropped["messages"][1]["content"][2:]
    assert context_payload_matches("anthropic", dropped, messages, TOOLS)


def test_p3_openai_wire_roundtrips_reasoning_item():
    messages = wire([ITEM, THINKING])
    # Not a Chat Completions standard field: never sent unless the model declares it.
    assert openai_wire_messages(messages) == openai_wire_messages(wire())
    assert context_payload_matches(
        "openai", {"messages": openai_wire_messages(wire()), "tools": TOOLS}, messages, TOOLS
    )
    native = openai_wire_messages(messages, reasoning_passthrough=True)
    assert native[2]["reasoning"] == [
        {"type": "reasoning", "id": ITEM["id"], "encrypted_content": ITEM["encrypted_content"]}
    ]
    assert SIGNATURE not in json.dumps(native)
    assert all("reasoning" not in message for message in (native[0], native[1], native[3]))
    assert (
        openai_wire_messages(wire([THINKING]), reasoning_passthrough=True)[2].keys()
        == wire()[2].keys()
    )
    payload = {"messages": native, "tools": TOOLS}
    assert context_payload_matches("openai", payload, messages, TOOLS, reasoning_passthrough=True)
    tampered = json.loads(json.dumps(payload))
    tampered["messages"][2]["reasoning"][0]["encrypted_content"] += "x"
    assert not context_payload_matches(
        "openai", tampered, messages, TOOLS, reasoning_passthrough=True
    )
    # A request without the frozen item is not the reviewed context.
    assert not context_payload_matches(
        "openai", {"messages": wire(), "tools": TOOLS}, messages, TOOLS, reasoning_passthrough=True
    )


# --- adapters capture reasoning on both invoke and stream ------------------------


def _sse(events, *, done=False):
    body = "".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events)
    return (body + ("data: [DONE]\n\n" if done else "")).encode()


def _with_thinking(model, mode, budget=None):
    model.model.settings = model.model.settings.model_copy(
        update={"thinking_mode": mode, "thinking_budget_tokens": budget}
    )
    return model


async def _anthropic(body, content_type, seen, *, mode=None, budget=None, thinking=False):
    def handle(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, content=body, headers={"content-type": content_type})

    model = resolved_chat_model(
        provider=InferenceProvider.ANTHROPIC,
        base_url="https://x.test",
        max_output_tokens=4096,
        capabilities=InferenceCapabilities(reasoning_passthrough=True),
    )
    llm = AnthropicLLM(_with_thinking(model, mode, budget), thinking_enabled=thinking)
    await llm._client.aclose()
    llm._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    return llm


async def _openai(body, content_type, seen, *, passthrough=True):
    def handle(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, content=body, headers={"content-type": content_type})

    llm = OpenAILLM(
        resolved_chat_model(
            base_url="https://x.test/v1",
            capabilities=InferenceCapabilities(reasoning_passthrough=passthrough),
        )
    )
    await llm._client.close()
    llm._client = openai.AsyncOpenAI(
        base_url="https://x.test/v1",
        api_key="k",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    return llm


@pytest.mark.asyncio
async def test_p3_anthropic_invoke_and_stream_capture_thinking_with_signature():
    seen = []
    body = {
        "model": "m",
        "content": [
            {"type": "thinking", "thinking": THINKING["thinking"], "signature": SIGNATURE},
            {"type": "redacted_thinking", "data": REDACTED["data"]},
            {"type": "tool_use", "id": "call_1", "name": "shell_exec", "input": {"command": "ls"}},
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 3, "output_tokens": 4},
    }
    llm = await _anthropic(json.dumps(body).encode(), "application/json", seen)
    result = await llm.invoke(wire([THINKING]), tools=TOOLS)
    assert result["reasoning_blocks"] == [THINKING, REDACTED]
    # The replayed request carried the previous turn's block verbatim.
    assert seen[0]["messages"][1]["content"][0]["signature"] == SIGNATURE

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
            "delta": {"type": "thinking_delta", "thinking": "Let me check "},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "the files first."},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": SIGNATURE},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "redacted_thinking", "data": REDACTED["data"]},
        },
        {"type": "content_block_stop", "index": 1},
        {
            "type": "content_block_start",
            "index": 2,
            "content_block": {"type": "tool_use", "id": "call_1", "name": "shell_exec"},
        },
        {
            "type": "content_block_delta",
            "index": 2,
            "delta": {"type": "input_json_delta", "partial_json": '{"command": "ls"}'},
        },
        {"type": "content_block_stop", "index": 2},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {}},
    ]
    llm = await _anthropic(_sse(events), "text/event-stream", [])
    chunks = [chunk async for chunk in llm.stream_invoke(wire(), tools=TOOLS)]
    # Raw thinking is never a display delta, even where a summary may be shown.
    assert all("reasoning_content" not in c for c in chunks)
    assert "Let me check" not in json.dumps([c for c in chunks if "reasoning_blocks" not in c])
    # The signature never appears in a display chunk; blocks arrive once, on the terminal.
    assert all(SIGNATURE not in json.dumps(c) for c in chunks if "reasoning_blocks" not in c)
    terminal = [c for c in chunks if "finish_reason" in c]
    assert terminal == [{"finish_reason": "tool_calls", "reasoning_blocks": [THINKING, REDACTED]}]


@pytest.mark.asyncio
async def test_p3_openai_invoke_and_stream_capture_encrypted_reasoning_items():
    native_item = {k: v for k, v in ITEM.items() if k != "provider"}
    seen = []
    body = {
        "id": "c1",
        "object": "chat.completion",
        "created": 0,
        "model": "m",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [CALL],
                    "reasoning": [{**native_item, "summary": []}],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
    }
    llm = await _openai(json.dumps(body).encode(), "application/json", seen)
    result = await llm.invoke(wire([ITEM]), tools=TOOLS)
    assert result["reasoning_blocks"] == [ITEM]
    assert seen[0]["messages"][2]["reasoning"] == [native_item]
    undeclared = []
    llm = await _openai(
        json.dumps(body).encode(), "application/json", undeclared, passthrough=False
    )
    await llm.invoke(wire([ITEM]), tools=TOOLS)
    assert all("reasoning" not in message for message in undeclared[0]["messages"])

    base = {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "m"}

    def chunk(delta, finish=None):
        return {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    events = [
        chunk({"role": "assistant", "reasoning": [native_item]}),
        chunk({"tool_calls": [{"index": 0, **CALL}]}),
        chunk({}, "tool_calls"),
        {**base, "choices": [], "usage": body["usage"]},
    ]
    llm = await _openai(_sse(events, done=True), "text/event-stream", [])
    chunks = [item async for item in llm.stream_invoke(wire(), tools=TOOLS)]
    assert all(
        ITEM["encrypted_content"] not in json.dumps(c)
        for c in chunks
        if "reasoning_blocks" not in c
    )
    assert [c for c in chunks if "finish_reason" in c] == [
        {"finish_reason": "tool_calls", "reasoning_blocks": [ITEM]}
    ]


_ANSWER = {
    "model": "m",
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 3, "output_tokens": 4},
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("thinking", "mode", "budget", "expected"),
    [
        (True, "adaptive", None, {"type": "adaptive"}),
        (True, "budget", 2048, {"type": "enabled", "budget_tokens": 2048}),
        (False, "adaptive", None, None),
        (True, None, None, None),
    ],
)
async def test_p3_anthropic_thinking_parameter_replaces_sampling_controls(
    thinking, mode, budget, expected
):
    seen = []
    llm = await _anthropic(
        json.dumps(_ANSWER).encode(),
        "application/json",
        seen,
        mode=mode,
        budget=budget,
        thinking=thinking,
    )
    await llm.invoke(wire(), tools=TOOLS, tool_choice={"type": "auto"})
    sent = seen[0]
    assert sent.get("thinking") == expected
    # Thinking requires default sampling; otherwise the configured temperature is sent.
    assert ("temperature" in sent) is (expected is None)
    assert sent["tool_choice"] == {"type": "auto"}
    if expected is not None:
        from app.domain.evaluation.budget_capabilities import BudgetProfile

        profile = BudgetProfile.model_validate(
            {
                "endpoint_id": "e",
                "model": "claude-haiku-4-5-20251001",
                "profile": "anthropic-haiku45-messages-v1",
            }
        )
        # The budget payload guard accepts exactly this native request shape.
        profile.bound(
            {**sent, "model": profile.model}, output=sent["max_tokens"], reasoning_passthrough=True
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call",
    [
        {"tool_choice": {"type": "tool", "name": "shell_exec"}},
        {"tool_choice": {"type": "any"}},
        {"response_schema": {"schema": {"type": "object"}}},
    ],
)
async def test_p3_anthropic_forced_tool_choice_with_thinking_fails_closed(call):
    seen = []
    llm = await _anthropic(
        json.dumps(_ANSWER).encode(), "application/json", seen, mode="adaptive", thinking=True
    )
    with pytest.raises(ValueError, match="MODEL_THINKING_TOOL_CHOICE_UNSUPPORTED"):
        await llm.invoke(wire(), tools=TOOLS, **call)
    with pytest.raises(ValueError, match="MODEL_THINKING_TOOL_CHOICE_UNSUPPORTED"):
        async for _ in llm.stream_invoke(wire(), tools=TOOLS, **call):
            pass
    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [True, False])
async def test_p3_typed_budget_enables_thinking_only_on_the_prepared_path(typed):
    from types import SimpleNamespace

    from app.infrastructure.external.llm.resilient_llm import create_resilient_llm

    created = []

    class Factory:
        def create_model_client(self, model, *, thinking_enabled=False):
            created.append((model.thinking_mode, thinking_enabled))
            return AnthropicLLM(model, thinking_enabled=thinking_enabled)

    model = resolved_chat_model(
        provider=InferenceProvider.ANTHROPIC,
        base_url="https://x.test",
        max_output_tokens=4096,
        capabilities=InferenceCapabilities(reasoning_passthrough=True),
    )
    client = create_resilient_llm(
        _with_thinking(model, "adaptive"),
        policy=SimpleNamespace(),
        thinking_enabled=True,
        inference_model_service=None,
        scope=None,
        breaker=None,
        provider_catalog=None,
        model_client_factory=Factory(),
        metrics=None,
        typed_thinking=typed,
    )
    assert created == [("adaptive", True)] if typed else [(None, False)]
    seen = []
    inner = client._inner
    await inner._client.aclose()
    inner._client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: (
                seen.append(json.loads(request.content)) or httpx.Response(200, json=_ANSWER)
            )
        )
    )
    forced = {"type": "tool", "name": "shell_exec"}
    if typed:
        with pytest.raises(ValueError, match="MODEL_THINKING_TOOL_CHOICE_UNSUPPORTED"):
            await inner.invoke(wire(), tools=TOOLS, tool_choice=forced)
        await inner.invoke(wire(), tools=TOOLS)
        assert seen[0]["thinking"] == {"type": "adaptive"}
        assert "temperature" not in seen[0]
    else:
        # Legacy (non-context) calls are byte-for-byte what they were before.
        await inner.invoke(wire(), tools=TOOLS, tool_choice=forced)
        assert "thinking" not in seen[0]
        assert seen[0]["temperature"] == 0.7
        assert seen[0]["tool_choice"] == forced
    await client.aclose()


_SIGNATURE_400 = {
    "type": "error",
    "error": {
        "type": "invalid_request_error",
        "message": "Invalid `signature` in `thinking` block. "
        "The block is bound to a different conversation.",
    },
}


class _Dropped:
    def __init__(self):
        self.calls = []

    def add(self, amount, attributes=None):
        self.calls.append((amount, attributes))


def _sse_answer():
    events = [
        {"type": "message_start", "message": {"model": "m", "usage": {"input_tokens": 3}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {}},
    ]
    return _sse(events)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("rejections", [1, 2])
async def test_p3_rejected_signature_drops_reasoning_and_retries_once(
    monkeypatch, stream, rejections
):
    from app.infrastructure.external.llm import anthropic_llm

    dropped = _Dropped()
    monkeypatch.setattr(anthropic_llm, "_REASONING_DROPPED", dropped)
    seen = []

    def handle(request):
        seen.append(json.loads(request.content))
        if len(seen) <= rejections:
            return httpx.Response(400, json=_SIGNATURE_400)
        if stream:
            return httpx.Response(
                200, content=_sse_answer(), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, json=_ANSWER)

    model = _with_thinking(
        resolved_chat_model(
            provider=InferenceProvider.ANTHROPIC,
            base_url="https://x.test",
            max_output_tokens=4096,
            capabilities=InferenceCapabilities(reasoning_passthrough=True),
        ),
        "adaptive",
    )
    llm = AnthropicLLM(model, thinking_enabled=True)
    await llm._client.aclose()
    llm._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    messages = wire([THINKING, REDACTED])

    async def call():
        if stream:
            return [chunk async for chunk in llm.stream_invoke(messages, tools=TOOLS)]
        return await llm.invoke(messages, tools=TOOLS)

    if rejections == 1:
        result = await call()
        assert (result[0]["content"] if stream else result["content"]) == "ok"
    else:
        with pytest.raises(ServerRequestsError, match="signature"):
            await call()
    # Exactly one retry, on the same model, with every thinking block removed
    # and nothing else changed; a second rejection is never retried again.
    assert len(seen) == 2
    assert seen[0]["model"] == seen[1]["model"]
    first, second = seen[0]["messages"][1]["content"], seen[1]["messages"][1]["content"]
    assert [b["type"] for b in first] == ["thinking", "redacted_thinking", "text", "tool_use"]
    assert second == first[2:]
    assert {k: v for k, v in seen[0].items() if k != "messages"} == {
        k: v for k, v in seen[1].items() if k != "messages"
    }
    assert seen[1]["thinking"] == {"type": "adaptive"}
    assert dropped.calls == [(1, {"reason": "signature_bound_to_different_conversation"})]
    # The frozen-context permit accepts the dropped form, and only that form.
    assert context_payload_matches("anthropic", seen[1], messages, TOOLS)
    edited = json.loads(json.dumps(seen[1]))
    edited["messages"][1]["content"][0]["text"] = "edited"
    assert not context_payload_matches("anthropic", edited, messages, TOOLS)


@pytest.mark.asyncio
async def test_p3_other_400s_and_blockless_requests_are_not_reasoning_retries(monkeypatch):
    from app.infrastructure.external.llm import anthropic_llm

    dropped = _Dropped()
    monkeypatch.setattr(anthropic_llm, "_REASONING_DROPPED", dropped)
    seen = []
    other = {"type": "error", "error": {"type": "invalid_request_error", "message": "bad tools"}}

    def handle(request):
        seen.append(json.loads(request.content))
        return httpx.Response(400, json=other if len(seen) == 1 else _SIGNATURE_400)

    llm = AnthropicLLM(
        resolved_chat_model(provider=InferenceProvider.ANTHROPIC, base_url="https://x.test")
    )
    await llm._client.aclose()
    llm._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    with pytest.raises(ServerRequestsError):
        await llm.invoke(wire([THINKING]), tools=TOOLS)
    # A generic 400 keeps the existing prompt-cache fallback (with blocks intact);
    # the signature rejection that follows is not answered by dropping reasoning.
    assert len(seen) == 2
    assert seen[1]["messages"][1]["content"][0]["type"] == "thinking"
    seen.clear()
    with pytest.raises(ServerRequestsError):
        await llm.invoke(wire(), tools=TOOLS)
    assert dropped.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_p3_tampered_signature_400_is_never_strip_retried(monkeypatch, stream):
    from app.infrastructure.external.llm import anthropic_llm

    dropped = _Dropped()
    monkeypatch.setattr(anthropic_llm, "_REASONING_DROPPED", dropped)
    tampered = {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": "Invalid `signature` in `thinking` block.",
        },
    }
    seen = []

    def handle(request):
        seen.append(json.loads(request.content))
        return httpx.Response(400, json=tampered)

    model = _with_thinking(
        resolved_chat_model(
            provider=InferenceProvider.ANTHROPIC,
            base_url="https://x.test",
            max_output_tokens=4096,
            capabilities=InferenceCapabilities(reasoning_passthrough=True),
        ),
        "adaptive",
    )
    llm = AnthropicLLM(model, thinking_enabled=True)
    await llm._client.aclose()
    llm._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))

    async def call():
        if stream:
            async for _ in llm.stream_invoke(wire([THINKING]), tools=TOOLS):
                pass
        else:
            await llm.invoke(wire([THINKING]), tools=TOOLS)

    with pytest.raises(ServerRequestsError, match="Invalid `signature` in `thinking` block"):
        await call()
    # No reasoning-dropping retry and no metric. The only resend is the existing
    # prompt-cache fallback, and it keeps the signed block unchanged.
    assert dropped.calls == []
    assert all(body["messages"][1]["content"][0]["signature"] == SIGNATURE for body in seen)
    assert len(seen) == 2
