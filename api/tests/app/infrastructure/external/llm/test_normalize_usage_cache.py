"""Cache token categories and per-send latency evidence (unknown stays None)."""

import pytest

from app.application.ports.inference_dispatch import dispatch_context
from app.infrastructure.external.llm.base_llm import normalize_usage


def test_anthropic_cache_fields_normalized():
    usage = normalize_usage(
        {
            "input_tokens": 10,
            "output_tokens": 3,
            "cache_read_input_tokens": 7,
            "cache_creation_input_tokens": 2,
        },
        provider="anthropic",
    )
    assert usage["cache_read_tokens"] == 7
    assert usage["cache_write_tokens"] == 2
    assert usage["prompt_tokens"] == 19


def test_openai_cached_tokens_are_reads_and_writes_unknown():
    usage = normalize_usage(
        {
            "prompt_tokens": 50,
            "completion_tokens": 4,
            "total_tokens": 54,
            "prompt_tokens_details": {"cached_tokens": 32},
        },
        provider="openai",
    )
    assert usage["cache_read_tokens"] == 32
    assert usage["cache_write_tokens"] is None


def test_gemini_cached_content_is_read():
    usage = normalize_usage(
        {"promptTokenCount": 40, "candidatesTokenCount": 2, "cachedContentTokenCount": 25},
        provider="gemini",
    )
    assert usage["cache_read_tokens"] == 25
    assert usage["cache_write_tokens"] is None


def test_missing_cache_fields_stay_unknown():
    u = normalize_usage(
        {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}, provider="openai"
    )
    assert u["cache_read_tokens"] is None
    assert u["cache_write_tokens"] is None
    a = normalize_usage({"input_tokens": 5, "output_tokens": 1}, provider="anthropic")
    assert a["cache_read_tokens"] is None
    assert a["cache_write_tokens"] is None
    empty = normalize_usage(None)
    assert empty["cache_read_tokens"] is None
    assert empty["cache_write_tokens"] is None


class _Guard:
    def __init__(self):
        self.sent = []

    async def before_send(self, *args):
        return "receipt"

    async def after_send(self, identity, usage, revision, **_evidence):
        self.sent.append(usage)


@pytest.mark.asyncio
async def test_non_streaming_send_latency_is_total_with_zero_stream():
    from app.infrastructure.external.llm.dispatch import physical_send

    guard = _Guard()

    async def send():
        return {"usage": {"prompt_tokens": 3, "completion_tokens": 1}, "model": "m"}

    with dispatch_context(guard, None):
        await physical_send(send, {}, provider="openai")
    latency = guard.sent[0]["latency"]
    assert set(latency) == {"ttft_ms", "stream_ms", "total_ms"}
    assert type(latency["total_ms"]) is int
    assert latency["total_ms"] >= 0
    assert latency["ttft_ms"] == latency["total_ms"]
    assert latency["stream_ms"] == 0


@pytest.mark.asyncio
async def test_streaming_send_latency_splits_first_token_and_stream():
    from app.infrastructure.external.llm.dispatch import physical_send

    guard = _Guard()
    chunks = [
        {"model": "m", "choices": [{"index": 0, "delta": {"content": "a"}}]},
        {"model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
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
        received = [chunk async for chunk in stream]
    assert received == chunks
    latency = guard.sent[0]["latency"]
    assert all(type(latency[key]) is int and latency[key] >= 0 for key in latency)
    assert latency["ttft_ms"] + latency["stream_ms"] <= latency["total_ms"] + 1
