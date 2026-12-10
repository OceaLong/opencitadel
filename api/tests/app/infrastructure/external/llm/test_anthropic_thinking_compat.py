"""Anthropic thinking shape compatibility: never a provider error from the thinking config.

No real API is called: every send goes to an httpx mock transport or a replay cassette.
"""

import json
import logging
from uuid import uuid4

import httpx
import pytest

from app.application.evaluation.replay_transport import ReplayTransport
from app.application.ports.inference_dispatch import dispatch_context, replay_transport_context
from app.domain.errors import ServerRequestsError
from app.domain.evaluation.budget_capabilities import BudgetProfile
from app.domain.evaluation.cassette import (
    CassetteEntry,
    CassetteRejection,
    CassetteResponse,
    ModelCassette,
)
from app.domain.execution.context_models import context_digest
from app.domain.models.inference import InferenceCapabilities, InferenceProvider
from app.infrastructure.external.llm import anthropic_llm
from app.infrastructure.external.llm.anthropic_llm import AnthropicLLM
from tests.app.infrastructure.external.llm.inference_model_factory import resolved_chat_model

MESSAGES = [{"role": "user", "content": "hi"}]
_TOOL = {
    "type": "function",
    "function": {"name": "f", "description": "f", "parameters": {"type": "object"}},
}
ANSWER = {
    "model": "m",
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 3, "output_tokens": 4},
}
# Shapes of the provider's thinking-config rejections (budget on an
# adaptive-only model; adaptive on a model without it).
BUDGET_400 = {
    "type": "error",
    "error": {
        "type": "invalid_request_error",
        "message": "thinking.type.enabled is not supported for this model. "
        "Use thinking.type.adaptive and output_config.effort instead.",
    },
}
ADAPTIVE_400 = {
    "type": "error",
    "error": {
        "type": "invalid_request_error",
        "message": "thinking.type: Input tag 'adaptive' found using 'type' does not match "
        "any of the expected tags: 'disabled', 'enabled'",
    },
}


@pytest.fixture(autouse=True)
def fresh_process(monkeypatch):
    anthropic_llm.reset_thinking_compatibility()
    adjusted = _Counter()
    monkeypatch.setattr(anthropic_llm, "_THINKING_ADJUSTED", adjusted)
    yield adjusted
    anthropic_llm.reset_thinking_compatibility()


class _Counter:
    def __init__(self):
        self.calls = []

    def add(self, amount, attributes=None):
        self.calls.append(attributes)


def _sse_answer():
    events = [
        {"type": "message_start", "message": {"model": "m", "usage": {"input_tokens": 3}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {}},
    ]
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()


def _llm(model_name, mode, budget=None, *, max_tokens=8192, handle=None, seen=None):
    model = resolved_chat_model(
        provider=InferenceProvider.ANTHROPIC,
        base_url="https://x.test",
        model_name=model_name,
        max_output_tokens=max_tokens,
        capabilities=InferenceCapabilities(reasoning_passthrough=True),
    )
    model.model.settings = model.model.settings.model_copy(
        update={"thinking_mode": mode, "thinking_budget_tokens": budget}
    )
    llm = AnthropicLLM(model, thinking_enabled=True)

    def default(request):
        body = json.loads(request.content)
        if body.get("stream"):
            return httpx.Response(
                200, content=_sse_answer(), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, json=ANSWER)

    def record(request):
        seen.append(json.loads(request.content))
        return (handle or default)(request)

    llm._client = httpx.AsyncClient(transport=httpx.MockTransport(record))
    return llm


async def _call(llm, stream):
    if stream:
        return [chunk async for chunk in llm.stream_invoke(MESSAGES)]
    return await llm.invoke(MESSAGES)


def _guard_accepts(sent):
    profile = BudgetProfile.model_validate(
        {
            "endpoint_id": "e",
            "model": "claude-haiku-4-5-20251001",
            "profile": "anthropic-haiku45-messages-v1",
        }
    )
    profile.bound(
        {**sent, "model": profile.model}, output=sent["max_tokens"], reasoning_passthrough=True
    )


# --- the model-family table decides before anything is sent -------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("name", "mode", "budget", "max_tokens", "expected"),
    [
        ("claude-opus-5-5", "budget", 4096, 8192, {"type": "adaptive"}),
        ("claude-sonnet-5-5", "budget", 2048, 8192, {"type": "adaptive"}),
        (
            "claude-haiku-4-5-20251001",
            "adaptive",
            None,
            8192,
            {"type": "enabled", "budget_tokens": 2048},
        ),
        (
            "claude-haiku-4-5-20251001",
            "adaptive",
            None,
            1500,
            {"type": "enabled", "budget_tokens": 1499},
        ),
        ("claude-sonnet-4-6", "budget", 2048, 8192, {"type": "enabled", "budget_tokens": 2048}),
        ("claude-sonnet-4-6", "adaptive", None, 8192, {"type": "adaptive"}),
    ],
)
async def test_table_maps_the_configured_mode_to_an_accepted_shape(
    stream, name, mode, budget, max_tokens, expected
):
    seen = []
    llm = _llm(name, mode, budget, max_tokens=max_tokens, seen=seen)
    await _call(llm, stream)
    assert len(seen) == 1
    sent = seen[0]
    assert sent["thinking"] == expected
    # max_tokens is the configured cap either way; sampling stays off while thinking.
    assert sent["max_tokens"] == max_tokens
    assert "temperature" not in sent
    _guard_accepts(sent)


@pytest.mark.asyncio
async def test_adaptive_on_budget_only_model_without_room_tries_adaptive_first():
    seen = []

    def handle(request):
        body = json.loads(request.content)
        if "thinking" in body:
            return httpx.Response(400, json=ADAPTIVE_400)
        return httpx.Response(200, json=ANSWER)

    llm = _llm("claude-haiku-4-5", "adaptive", max_tokens=1024, handle=handle, seen=seen)
    await llm.invoke(MESSAGES)
    # The table alone never silently drops thinking; only after the live refusal,
    # with no fitting budget, the single resend goes without thinking.
    assert seen[0]["thinking"] == {"type": "adaptive"}
    assert "thinking" not in seen[1]
    # An ordinary request for a model that accepts sampling: temperature is sent again.
    assert seen[1]["temperature"] == 0.7
    assert len(seen) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_claude_3_without_thinking_support_never_sends_thinking(stream):
    seen = []
    llm = _llm("claude-3-5-sonnet-20241022", "adaptive", seen=seen)
    await _call(llm, stream)
    assert "thinking" not in seen[0]
    assert seen[0]["temperature"] == 0.7
    # No thinking is sent, so a forced tool choice is allowed.
    seen.clear()
    await llm.invoke(MESSAGES, tools=[_TOOL], tool_choice={"type": "any"})
    assert seen[0]["tool_choice"] == {"type": "any"}
    assert "thinking" not in seen[0]


@pytest.mark.asyncio
async def test_forced_tool_choice_still_fails_closed_when_thinking_is_sent():
    seen = []
    llm = _llm("claude-opus-5-5", "budget", 2048, seen=seen)
    with pytest.raises(ValueError, match="MODEL_THINKING_TOOL_CHOICE_UNSUPPORTED"):
        await llm.invoke(MESSAGES, tools=[_TOOL], tool_choice={"type": "any"})
    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_wrong_table_entry_recovers_from_a_live_refusal(stream, fresh_process):
    # A gateway serving this name refuses adaptive although the table says adaptive-only.
    seen = []

    def handle(request):
        body = json.loads(request.content)
        if body.get("thinking") == {"type": "adaptive"}:
            return httpx.Response(400, json=ADAPTIVE_400)
        if body.get("stream"):
            return httpx.Response(
                200, content=_sse_answer(), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, json=ANSWER)

    llm = _llm("claude-opus-5-5", "budget", 4096, handle=handle, seen=seen)
    await _call(llm, stream)
    assert [body["thinking"] for body in seen] == [
        {"type": "adaptive"},
        {"type": "enabled", "budget_tokens": 4096},
    ]
    seen.clear()
    await _call(_llm("claude-opus-5-5", "budget", 4096, handle=handle, seen=seen), stream)
    assert [body["thinking"] for body in seen] == [{"type": "enabled", "budget_tokens": 4096}]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_both_forms_refused_are_learned_and_then_thinking_is_off(stream):
    seen = []

    def handle(request):
        body = json.loads(request.content)
        if body.get("thinking") == {"type": "adaptive"}:
            return httpx.Response(400, json=ADAPTIVE_400)
        if "thinking" in body:
            return httpx.Response(400, json=BUDGET_400)
        if body.get("stream"):
            return httpx.Response(
                200, content=_sse_answer(), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, json=ANSWER)

    llm = _llm("claude-opus-5-5", "budget", 2048, handle=handle, seen=seen)
    with pytest.raises(ServerRequestsError):
        await _call(llm, stream)
    assert len(seen) == 2
    assert anthropic_llm._REJECTED_THINKING[("https://x.test", "claude-opus-5-5")] == {
        "adaptive",
        "budget",
    }
    seen.clear()
    await _call(_llm("claude-opus-5-5", "budget", 2048, handle=handle, seen=seen), stream)
    assert len(seen) == 1
    assert "thinking" not in seen[0]
    # Adaptive-only models refuse sampling parameters: none are sent without thinking.
    assert "temperature" not in seen[0]


@pytest.mark.asyncio
async def test_adjustment_is_logged_once_and_counted_per_send(caplog, fresh_process):
    seen = []
    llm = _llm("claude-opus-5-5", "budget", 4096, seen=seen)
    with caplog.at_level(logging.WARNING, logger=anthropic_llm.__name__):
        await llm.invoke(MESSAGES)
        await llm.invoke(MESSAGES)
    warnings = [
        r for r in caplog.records if "configured thinking budget sent as adaptive" in r.message
    ]
    assert len(warnings) == 1
    assert (
        fresh_process.calls
        == [{"from": "budget", "to": "adaptive", "reason": "budget_unsupported", "source": "table"}]
        * 2
    )


# --- a 400 the table did not predict: one compatible resend, remembered ---------


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("mode", "budget", "rejection", "first", "second"),
    [
        (
            "budget",
            2048,
            BUDGET_400,
            {"type": "enabled", "budget_tokens": 2048},
            {"type": "adaptive"},
        ),
        (
            "adaptive",
            None,
            ADAPTIVE_400,
            {"type": "adaptive"},
            {"type": "enabled", "budget_tokens": 2048},
        ),
    ],
)
async def test_unknown_model_rejection_retries_once_and_is_remembered(
    stream, mode, budget, rejection, first, second, fresh_process
):
    seen = []

    def handle(request):
        body = json.loads(request.content)
        if body.get("thinking") == first:
            return httpx.Response(400, json=rejection)
        if body.get("stream"):
            return httpx.Response(
                200, content=_sse_answer(), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, json=ANSWER)

    llm = _llm("my-proxy-model", mode, budget, handle=handle, seen=seen)
    result = await _call(llm, stream)
    assert (result[0]["content"] if stream else result["content"]) == "ok"
    assert [body["thinking"] for body in seen] == [first, second]
    # Nothing but the thinking shape changes between the two sends.
    assert {k: v for k, v in seen[0].items() if k != "thinking"} == {
        k: v for k, v in seen[1].items() if k != "thinking"
    }
    _guard_accepts(seen[1])
    # The process remembers: the next call sends the compatible shape directly.
    seen.clear()
    await _call(_llm("my-proxy-model", mode, budget, handle=handle, seen=seen), stream)
    assert [body["thinking"] for body in seen] == [second]
    assert [call["source"] for call in fresh_process.calls] == ["rejection", "learned"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_second_thinking_rejection_is_final(stream):
    seen = []

    def handle(request):
        return httpx.Response(400, json=BUDGET_400)

    llm = _llm("my-proxy-model", "budget", 2048, handle=handle, seen=seen)
    with pytest.raises(ServerRequestsError, match="thinking"):
        await _call(llm, stream)
    # Exactly one compatible resend; no prompt-cache resend, no loop.
    assert [body["thinking"] for body in seen] == [
        {"type": "enabled", "budget_tokens": 2048},
        {"type": "adaptive"},
    ]


@pytest.mark.asyncio
async def test_other_400s_are_not_thinking_retries(fresh_process):
    seen = []
    other = {"type": "error", "error": {"type": "invalid_request_error", "message": "bad tools"}}
    llm = _llm(
        "my-proxy-model",
        "budget",
        2048,
        handle=lambda r: httpx.Response(400, json=other),
        seen=seen,
    )
    with pytest.raises(ServerRequestsError):
        await llm.invoke(MESSAGES)
    # Only the pre-existing prompt-cache resend, with the same thinking shape.
    assert [body["thinking"] for body in seen] == [{"type": "enabled", "budget_tokens": 2048}] * 2
    assert fresh_process.calls == []
    assert anthropic_llm._REJECTED_THINKING == {}


@pytest.mark.parametrize(
    "message",
    [
        "Invalid `signature` in `thinking` block.",
        "Thinking may not be enabled when tool_choice forces tool use.",
        "`temperature` may only be set to 1 when thinking is enabled.",
        "messages: text content blocks must be non-empty",
        "`max_tokens` must be greater than `thinking.budget_tokens`",
        "thinking.budget_tokens: Input should be greater than or equal to 1024",
        "thinking: field required when thinking.type is enabled",
    ],
)
def test_non_shape_errors_are_not_thinking_config_rejections(message):
    body = json.dumps({"error": {"type": "invalid_request_error", "message": message}}).encode()
    assert not anthropic_llm._thinking_config_rejected(400, body)


def test_shape_errors_are_recognised():
    assert anthropic_llm._thinking_config_rejected(400, json.dumps(BUDGET_400).encode())
    assert anthropic_llm._thinking_config_rejected(400, json.dumps(ADAPTIVE_400).encode())
    assert not anthropic_llm._thinking_config_rejected(500, json.dumps(BUDGET_400).encode())


# --- replay sends exactly the recorded effective request ------------------------


def _entry(ordinal, payload, **outcome):
    return CassetteEntry(
        ordinal=ordinal,
        logical_identity="model:0",
        attempt=0,
        fallback_ordinal=ordinal,
        native_payload_digest=context_digest(payload),
        provider="anthropic",
        request_model=payload["model"],
        **outcome,
    )


def _recorded(content="recorded"):
    return CassetteResponse(
        content=content,
        usage={"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        finish_reason="end_turn",
        response_model="m",
    )


class _Guard:
    def __init__(self):
        self.before = []

    async def before_send(self, model, payload):
        self.before.append(payload)
        return f"permit-{len(self.before)}"

    async def after_send(self, *args, **kwargs):
        return None

    async def after_completion(self, *args, **kwargs):
        return None


def _payload(thinking):
    payload = {
        "model": "my-proxy-model",
        "max_tokens": 8192,
        "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
    }
    if thinking is not None:
        payload["thinking"] = thinking
    return payload


async def _replay(llm, entries):
    transport = ReplayTransport(ModelCassette(run_id=uuid4(), entries=tuple(entries)))
    guard = _Guard()
    with dispatch_context(guard, None), replay_transport_context(transport):
        result = await llm.invoke(MESSAGES)
    return result, transport, guard


def _native(llm, thinking):
    # The exact native payload the adapter builds for MESSAGES.
    _system, converted = llm._convert_messages(MESSAGES)
    payload = {"model": "my-proxy-model", "max_tokens": 8192, "messages": converted}
    if thinking is not None:
        payload["thinking"] = thinking
    return payload


@pytest.mark.asyncio
async def test_replay_reproduces_a_recorded_rejection_and_compatible_resend():
    seen = []
    llm = _llm("my-proxy-model", "budget", 2048, seen=seen)
    budget = {"type": "enabled", "budget_tokens": 2048}
    result, transport, guard = await _replay(
        llm,
        [
            _entry(
                0,
                _native(llm, budget),
                rejection=CassetteRejection(status=400, code="invalid_request_error"),
            ),
            _entry(1, _native(llm, {"type": "adaptive"}), response=_recorded()),
        ],
    )
    assert result["content"] == "recorded"
    assert [p["thinking"] for p in guard.before] == [budget, {"type": "adaptive"}]
    assert transport.consumed == 2
    assert transport.real_sends == 0
    assert seen == []
    # A replayed rejection never teaches the live process.
    assert anthropic_llm._REJECTED_THINKING == {}


@pytest.mark.asyncio
async def test_replay_sends_the_recorded_learned_shape_without_process_memory():
    # Recorded after the recording process had learned the fallback: one send, adaptive.
    llm = _llm("my-proxy-model", "budget", 2048, seen=[])
    result, transport, guard = await _replay(
        llm, [_entry(0, _native(llm, {"type": "adaptive"}), response=_recorded())]
    )
    assert result["content"] == "recorded"
    assert [p["thinking"] for p in guard.before] == [{"type": "adaptive"}]
    assert transport.consumed == 1


@pytest.mark.asyncio
async def test_replay_ignores_live_learned_memory():
    # This process learned "no budget", but the recording sent budget first.
    anthropic_llm._REJECTED_THINKING[("https://x.test", "my-proxy-model")] = frozenset({"budget"})
    llm = _llm("my-proxy-model", "budget", 2048, seen=[])
    budget = {"type": "enabled", "budget_tokens": 2048}
    result, _transport, guard = await _replay(
        llm, [_entry(0, _native(llm, budget), response=_recorded())]
    )
    assert result["content"] == "recorded"
    assert [p["thinking"] for p in guard.before] == [budget]


def test_transport_expects_is_a_pure_peek():
    payload = _payload({"type": "adaptive"})
    transport = ReplayTransport(
        ModelCassette(run_id=uuid4(), entries=(_entry(0, payload, response=_recorded()),))
    )
    assert transport.expects(payload)
    assert not transport.expects(_payload(None))
    assert transport.consumed == 0
    assert transport.mismatch is None
