"""P3-04: stream_reset after the first chunk; candidate switch only before it."""

from unittest.mock import AsyncMock, MagicMock

import httpx
import openai
import pytest

from app.infrastructure.external.llm.resilient_llm import StreamInterrupted
from tests.app.application.execution.test_conversation_activities import request
from tests.app.application.execution.test_model_text_stream import setup
from tests.app.infrastructure.external.llm.test_resilient_llm import (
    ResilientLLMClient,
    _model,
    _policy,
)

DONE = [{"finish_reason": "stop"}, {"usage": {"prompt_tokens": 3, "completion_tokens": 4}}]


class ScriptedLLM:
    """Each stream_invoke call plays the next script; exceptions are raised in place."""

    model_name = "fake"
    temperature = 0.7
    max_tokens = 1024

    def __init__(self, *scripts):
        self.scripts = list(scripts)
        self.calls = 0

    async def invoke(self, *args, **kwargs):
        raise AssertionError("streaming path expected")

    async def stream_invoke(self, *args, **kwargs):
        script = self.scripts[self.calls]
        self.calls += 1
        for item in script:
            if isinstance(item, BaseException):
                raise item
            yield item


class Candidates:
    """Primary plus one fallback; records every candidate that served a chunk."""

    def __init__(self, primary_llm, fallback_llm, *, max_attempts):
        self.primary, self.fallback = _model("m1"), _model("m2")
        service = MagicMock()
        service.list_resolved_chat_models = AsyncMock(return_value=[self.primary, self.fallback])
        factory = MagicMock()
        factory.create_model_client.return_value = fallback_llm
        self.client = ResilientLLMClient(
            primary_llm,
            self.primary,
            policy=_policy(max_attempts_per_call=max_attempts),
            inference_model_service=service,
            model_client_factory=factory,
        )
        self.served: list[str] = []
        stream = self.client.stream_invoke

        async def tracked(*args, **kwargs):
            async for chunk in stream(*args, **kwargs):
                if "stream_reset" not in chunk:
                    self.served.append(self.client.active_model.id)
                yield chunk

        self.client.stream_invoke = tracked

    @property
    def switch_count(self) -> int:
        return sum(1 for a, b in zip(self.served, self.served[1:], strict=False) if a != b) + int(
            bool(self.served) and self.served[0] != self.primary.id
        )


async def _consume(client, chunks):
    """Collect chunks as they arrive, so the ones before the failure stay visible."""
    async for chunk in client.stream_invoke([{"role": "user", "content": "hi"}]):
        chunks.extend((chunk,))


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr("app.infrastructure.external.llm.resilient_llm.asyncio.sleep", AsyncMock())


@pytest.mark.asyncio
async def test_p3_a10_interrupt_after_first_chunk_emits_stream_reset_and_keeps_candidate():
    primary = ScriptedLLM(
        [{"content": "你好"}, RuntimeError("connection reset by peer")],
        [{"content": "重"}, {"content": "来"}, *DONE],
    )
    fallback = ScriptedLLM([{"content": "fallback"}, *DONE])
    candidates = Candidates(primary, fallback, max_attempts=2)
    handler, context, objects, _client, _usage, reports = setup(client=candidates.client)

    outcome = await handler.execute(request("model.call"), context)

    assert outcome.status == "succeeded"
    assert [(r.kind, r.seq, r.text) for r in reports if r.kind != "step"] == [
        ("text_delta", 0, "你好"),
        ("stream_reset", None, None),
        ("text_delta", 0, "重"),
        ("text_delta", 1, "来"),
    ]
    assert objects.written[0][1]["message"]["content"] == "重来"
    assert candidates.switch_count == 0
    assert set(candidates.served) == {"m1"}
    assert primary.calls == 2
    assert fallback.calls == 0


@pytest.mark.asyncio
async def test_p3_interrupt_before_first_chunk_may_fallback_without_reset():
    primary = ScriptedLLM([RuntimeError("503 service unavailable")])
    fallback = ScriptedLLM([{"content": "备用"}, *DONE])
    candidates = Candidates(primary, fallback, max_attempts=1)
    handler, context, objects, _client, _usage, reports = setup(client=candidates.client)

    outcome = await handler.execute(request("model.call"), context)

    assert outcome.status == "succeeded"
    assert [(r.kind, r.seq, r.text) for r in reports if r.kind != "step"] == [
        ("text_delta", 0, "备用"),
    ]
    assert candidates.switch_count == 1
    assert objects.written[0][1]["message"]["content"] == "备用"


@pytest.mark.asyncio
async def test_p3_interrupt_after_first_chunk_exhausted_never_switches_candidate():
    primary = ScriptedLLM(
        [{"content": "a"}, RuntimeError("connection reset")],
        [{"content": "b"}, RuntimeError("connection reset")],
    )
    fallback = ScriptedLLM([{"content": "fallback"}, *DONE])
    candidates = Candidates(primary, fallback, max_attempts=2)

    chunks = []
    with pytest.raises(StreamInterrupted) as raised:
        await _consume(candidates.client, chunks)

    assert raised.value.after_first_chunk is True
    assert isinstance(raised.value, RuntimeError)
    assert chunks == [{"content": "a"}, {"stream_reset": True}, {"content": "b"}]
    assert fallback.calls == 0
    assert candidates.switch_count == 0


@pytest.mark.asyncio
async def test_p3_non_retriable_interrupt_after_first_chunk_does_not_reset():
    primary = ScriptedLLM([{"content": "a"}, ValueError("malformed provider frame")])
    candidates = Candidates(primary, ScriptedLLM(), max_attempts=3)

    chunks = []
    with pytest.raises(StreamInterrupted):
        await _consume(candidates.client, chunks)

    assert chunks == [{"content": "a"}]
    assert primary.calls == 1


_REQUEST = httpx.Request("POST", "https://x.test/v1")


def _status_error(cls, status):
    return cls("provider error", response=httpx.Response(status, request=_REQUEST), body=None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadError("connection reset", request=_REQUEST),
        httpx.RemoteProtocolError("peer closed connection", request=_REQUEST),
        openai.APIConnectionError(request=_REQUEST),
        _status_error(openai.InternalServerError, 503),
    ],
    ids=["read_error", "remote_protocol", "openai_connection", "openai_503"],
)
async def test_p3_raw_transport_drop_after_first_chunk_resets_on_same_candidate(error):
    primary = ScriptedLLM([{"content": "a"}, error], [{"content": "b"}, *DONE])
    fallback = ScriptedLLM([{"content": "fallback"}, *DONE])
    candidates = Candidates(primary, fallback, max_attempts=3)

    chunks = []
    await _consume(candidates.client, chunks)

    assert chunks == [{"content": "a"}, {"stream_reset": True}, {"content": "b"}, *DONE]
    assert primary.calls == 2
    assert fallback.calls == 0
    assert candidates.switch_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        _status_error(openai.BadRequestError, 400),
        _status_error(openai.AuthenticationError, 401),
    ],
    ids=["bad_request", "auth"],
)
async def test_p3_non_retriable_sdk_error_after_first_chunk_raises_without_reset(error):
    primary = ScriptedLLM([{"content": "a"}, error], [{"content": "b"}, *DONE])
    candidates = Candidates(primary, ScriptedLLM(), max_attempts=3)

    chunks = []
    with pytest.raises(StreamInterrupted) as raised:
        await _consume(candidates.client, chunks)

    assert raised.value.__cause__ is error
    assert chunks == [{"content": "a"}]
    assert primary.calls == 1


@pytest.mark.asyncio
async def test_p3_exhausted_transport_drop_maps_to_provider_unavailable():
    drop = httpx.ReadError("connection reset", request=_REQUEST)
    primary = ScriptedLLM([{"content": "a"}, drop], [{"content": "b"}, drop])
    candidates = Candidates(primary, ScriptedLLM(), max_attempts=2)
    handler, context, objects, _client, _usage, reports = setup(client=candidates.client)

    outcome = await handler.execute(request("model.call"), context)

    assert outcome.failure_code == "MODEL_PROVIDER_UNAVAILABLE"
    assert not objects.written
    assert [r.kind for r in reports] == ["text_delta", "stream_reset", "text_delta"]


@pytest.mark.asyncio
async def test_p3_reset_backoff_past_call_budget_raises_stream_interrupted(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(
        "app.infrastructure.external.llm.resilient_llm.time.monotonic", lambda: now[0]
    )

    class LateDrop(ScriptedLLM):
        async def stream_invoke(self, *args, **kwargs):
            self.calls += 1
            yield {"content": "a"}
            now[0] = 119.5  # 120s budget: the 1s backoff would overrun it
            raise RuntimeError("connection reset")

    primary = LateDrop()
    candidates = Candidates(primary, ScriptedLLM(), max_attempts=3)

    chunks = []
    with pytest.raises(StreamInterrupted) as raised:
        await _consume(candidates.client, chunks)

    assert raised.value.after_first_chunk is True
    assert chunks == [{"content": "a"}]
    assert primary.calls == 1
