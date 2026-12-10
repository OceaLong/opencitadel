"""P5 cassette prerequisite: the transport hands a redacted response object to the guard."""

import httpx
import pytest

from app.application.ports.inference_dispatch import dispatch_context
from app.domain.models.inference import InferenceProvider
from tests.app.infrastructure.external.llm.inference_model_factory import resolved_chat_model


class _Guard:
    def __init__(self):
        self.sent = []
        self.completed = []

    async def before_send(self, *args):
        return "receipt"

    async def after_send(self, identity, usage, revision, *, response=None):
        self.sent.append((identity, usage, revision, response))

    async def after_completion(self, identity, revision, *, response=None, rejection=None):
        self.completed.append((identity, revision, response, rejection))


_TOOL_CALL = {
    "id": "call_1",
    "type": "function",
    "function": {"name": "search", "arguments": '{"q": "x"}'},
}


@pytest.mark.asyncio
async def test_physical_send_passes_redacted_response_to_after_send():
    from app.infrastructure.external.llm.dispatch import physical_send

    guard = _Guard()

    async def send():
        return {
            "id": "chatcmpl-secret-id",
            "model": "m",
            "system_fingerprint": "fp",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "hi", "tool_calls": [_TOOL_CALL]},
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        }

    with dispatch_context(guard, None):
        await physical_send(send, {}, provider="openai")
    [(identity, usage, revision, response)] = guard.sent
    assert (identity, revision) == ("receipt", "m")
    assert usage["prompt_tokens"] == 3
    assert response == {
        "content": "hi",
        "tool_calls": [_TOOL_CALL],
        "finish_reason": "tool_calls",
        "model": "m",
    }


@pytest.mark.asyncio
async def test_physical_send_redacts_anthropic_and_gemini_shapes():
    from app.infrastructure.external.llm.dispatch import physical_send

    guard = _Guard()

    async def anthropic():
        return {
            "id": "msg_1",
            "model": "claude",
            "stop_reason": "tool_use",
            "content": [
                {"type": "thinking", "thinking": "secret plan", "signature": "sig"},
                {"type": "text", "text": "a"},
                {"type": "tool_use", "id": "t1", "name": "search", "input": {"q": "x"}},
            ],
            "usage": {"input_tokens": 3, "output_tokens": 1},
        }

    async def gemini():
        return {
            "modelVersion": "g",
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "parts": [{"text": "b"}, {"functionCall": {"name": "f", "args": {}}}]
                    },
                }
            ],
            "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1},
        }

    with dispatch_context(guard, None):
        await physical_send(anthropic, {}, provider="anthropic")
        await physical_send(gemini, {}, provider="gemini")
    first, second = (sent[3] for sent in guard.sent)
    assert first["content"] == "a"
    assert first["tool_calls"] == [{"id": "t1", "name": "search", "input": {"q": "x"}}]
    assert first["finish_reason"] == "tool_use"
    assert first["model"] == "claude"
    # Reasoning text never leaves the transport; only a content reference does.
    assert len(first["reasoning_ref"]) == 64
    assert "secret plan" not in str(first)
    assert second == {
        "content": "b",
        "tool_calls": [{"name": "f", "args": {}}],
        "finish_reason": "STOP",
        "model": "g",
    }


@pytest.mark.asyncio
async def test_stream_evidence_assembles_response_once():
    from app.infrastructure.external.llm.dispatch import physical_send

    guard = _Guard()
    chunks = [
        {"model": "m", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "he"}}]},
        {"model": "m", "choices": [{"index": 0, "delta": {"content": "llo"}}]},
        {
            "model": "m",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "search", "arguments": '{"q":'},
                            }
                        ]
                    },
                }
            ],
        },
        {
            "model": "m",
            "choices": [
                {
                    "index": 0,
                    "delta": {"tool_calls": [{"index": 0, "function": {"arguments": ' "x"}'}}]},
                }
            ],
        },
        {"model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 1}},
    ]

    class Stream:
        async def __aiter__(self):
            for chunk in chunks:
                yield chunk

    async def send():
        return Stream()

    with dispatch_context(guard, None):
        stream = await physical_send(send, {}, provider="openai")
        assert [chunk async for chunk in stream] == chunks
        await stream.evidence.finish()
    assert len(guard.sent) == 1
    assert guard.completed == []
    assert guard.sent[0][3] == {
        "content": "hello",
        "tool_calls": [_TOOL_CALL | {"function": {"name": "search", "arguments": '{"q": "x"}'}}],
        "finish_reason": "tool_calls",
        "model": "m",
    }


@pytest.mark.asyncio
async def test_anthropic_stream_assembles_text_and_tool_input():
    from app.infrastructure.external.llm.dispatch import StreamEvidence

    guard = _Guard()
    evidence = StreamEvidence(guard, "receipt", "anthropic", {})
    for event in [
        {"type": "message_start", "message": {"model": "claude", "usage": {"input_tokens": 3}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "o"}},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": "t1", "name": "search", "input": {}},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"q":"x"}'},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 2},
        },
        {"type": "message_stop"},
    ]:
        evidence.observe(event)
    await evidence.finish()
    await evidence.finish()
    [(_, _, revision, response)] = guard.sent
    assert revision == "claude"
    assert response == {
        "content": "o",
        "tool_calls": [{"id": "t1", "name": "search", "input": {"q": "x"}}],
        "finish_reason": "tool_use",
        "model": "claude",
    }


@pytest.mark.asyncio
async def test_native_rejection_records_status_and_code_without_message():
    from app.infrastructure.external.llm.dispatch import physical_send

    model = resolved_chat_model(
        provider=InferenceProvider.OPENAI, base_url="https://api.openai.com/v1"
    )
    guard = _Guard()

    async def send():
        return httpx.Response(
            429,
            request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"),
            json={"error": {"message": "secret quota text", "code": "rate_limit_exceeded"}},
        )

    with dispatch_context(guard, model):
        response = await physical_send(send, {}, provider="openai")
    assert response.status_code == 429
    assert guard.completed == [
        ("receipt", None, None, {"status": 429, "code": "rate_limit_exceeded"})
    ]


@pytest.mark.asyncio
async def test_response_capture_failure_never_fails_the_send(monkeypatch):
    from app.infrastructure.external.llm import dispatch

    def broken(*args, **kwargs):
        raise RuntimeError("redaction bug")

    monkeypatch.setattr(dispatch, "_redacted_response", broken)
    guard = _Guard()

    async def send():
        return {"model": "m", "choices": [], "usage": {"prompt_tokens": 1}}

    with dispatch_context(guard, None):
        await dispatch.physical_send(send, {}, provider="openai")
    assert guard.sent[0][3] is None


@pytest.mark.asyncio
async def test_oversized_response_is_not_handed_over():
    from app.infrastructure.external.llm.dispatch import physical_send

    guard = _Guard()

    async def send():
        return {
            "model": "m",
            "choices": [{"index": 0, "message": {"content": "x" * (1024 * 1024 + 1)}}],
        }

    with dispatch_context(guard, None):
        await physical_send(send, {}, provider="openai")
    assert guard.sent[0][3] is None
