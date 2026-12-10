"""replay_full transport: cassette outcomes replace only the network send."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest

from app.application.evaluation.replay_transport import ReplayTransport
from app.application.ports.inference_dispatch import (
    dispatch_context,
    replay_transport_context,
)
from app.application.services.execution_usage_service import request_snapshot
from app.domain.evaluation.cassette import (
    CassetteEntry,
    CassetteRejection,
    CassetteResponse,
    ModelCassette,
)
from app.domain.evaluation.errors import ReplayMismatch
from app.domain.execution.context_models import context_digest
from app.domain.models.inference import InferenceProvider
from app.infrastructure.external.llm.base_llm import normalize_usage
from app.infrastructure.external.llm.dispatch import physical_send
from tests.app.infrastructure.external.llm.inference_model_factory import resolved_chat_model

PAYLOAD = {
    "model": "m",
    "messages": [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hi"},
    ],
}
USAGE = dict(
    normalize_usage(
        {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}, provider="openai"
    )
)


def _entry(ordinal, payload, *, logical="model:0", provider="openai", **outcome):
    return CassetteEntry(
        ordinal=ordinal,
        logical_identity=logical,
        attempt=0,
        fallback_ordinal=ordinal,
        native_payload_digest=context_digest(payload),
        provider=provider,
        request_model=payload.get("model", "m"),
        **outcome,
    )


def _response(content="recorded", **extra):
    return CassetteResponse(
        content=content,
        usage=USAGE,
        finish_reason="stop",
        response_model="m-2026",
        **extra,
    )


def _cassette(*entries):
    return ModelCassette(run_id=uuid4(), entries=entries)


class _Guard:
    def __init__(self):
        self.before, self.sent, self.completed = [], [], []

    async def before_send(self, model, payload):
        self.before.append(payload)
        return f"permit-{len(self.before)}"

    async def after_send(self, identity, usage, revision, *, response=None):
        self.sent.append((identity, usage, revision, response))

    async def after_completion(self, identity, revision, *, response=None, rejection=None):
        self.completed.append((identity, revision, rejection))


class _Captured(Exception):
    pass


class _CaptureGuard:
    """Records the native payload a client would send, then aborts before any send."""

    def __init__(self):
        self.payloads = []

    async def before_send(self, model, payload):
        self.payloads.append(payload)
        raise _Captured

    async def after_send(self, *args, **kwargs):  # pragma: no cover - never reached
        raise AssertionError


async def _native_payload(call):
    guard = _CaptureGuard()
    with dispatch_context(guard, None), pytest.raises(_Captured):
        await call()
    [payload] = guard.payloads
    return payload


@pytest.mark.asyncio
async def test_replay_returns_recorded_response_and_never_sends():
    transport = ReplayTransport(_cassette(_entry(0, PAYLOAD, response=_response())))
    send, guard = AsyncMock(), _Guard()
    with dispatch_context(guard, None), replay_transport_context(transport):
        resp = await physical_send(send, PAYLOAD, provider="openai")
    send.assert_not_called()
    assert resp.choices[0].message.content == "recorded"
    assert resp.usage.prompt_tokens == 3
    assert transport.real_sends == 0
    assert transport.consumed == 1
    [(identity, usage, revision, response)] = guard.sent
    assert (identity, revision) == ("permit-1", "m-2026")
    assert usage["prompt_tokens"] == 3
    assert usage["latency"]["ttft_ms"] is None
    assert response == {
        "content": "recorded",
        "tool_calls": [],
        "finish_reason": "stop",
        "model": "m-2026",
    }


@pytest.mark.asyncio
async def test_replay_returns_provider_native_dict():
    transport = ReplayTransport(_cassette(_entry(0, PAYLOAD, response=_response())))
    resp = await transport.replay(PAYLOAD, provider="openai")
    assert resp["choices"][0]["message"]["content"] == "recorded"
    assert resp["choices"][0]["finish_reason"] == "stop"
    assert transport.real_sends == 0


@pytest.mark.asyncio
async def test_mismatch_reports_first_divergent_field_without_sending():  # P5-A10
    transport = ReplayTransport(
        _cassette(_entry(0, PAYLOAD, response=_response())),
        requests={context_digest(PAYLOAD): request_snapshot(PAYLOAD)["request"]},
    )
    send = AsyncMock()
    changed = {
        **PAYLOAD,
        "messages": [{"role": "system", "content": "CHANGED"}, *PAYLOAD["messages"][1:]],
    }
    with replay_transport_context(transport), pytest.raises(ReplayMismatch) as e:
        await physical_send(send, changed, provider="openai")
    assert e.value.reason == "cassette_payload_mismatch"
    assert e.value.detail == {
        "expected": context_digest(PAYLOAD),
        "actual": context_digest(changed),
        "first_divergent_field": "/messages/0/content",
    }
    send.assert_not_called()
    assert transport.real_sends == 0
    assert transport.consumed == 0
    # Fail closed: once diverged, the original payload is refused too.
    with replay_transport_context(transport), pytest.raises(ReplayMismatch):
        await physical_send(send, PAYLOAD, provider="openai")
    assert transport.mismatch is e.value
    send.assert_not_called()


@pytest.mark.asyncio
async def test_mismatch_without_recorded_request_still_reports_digests():
    transport = ReplayTransport(_cassette(_entry(0, PAYLOAD, response=_response())))
    with pytest.raises(ReplayMismatch) as e:
        await transport.replay({**PAYLOAD, "model": "other"}, provider="openai")
    assert e.value.detail["expected"] == context_digest(PAYLOAD)
    assert e.value.detail["first_divergent_field"] is None


@pytest.mark.asyncio
async def test_replay_reproduces_rejected_primary_then_fallback():  # Review Focus 2
    from app.infrastructure.external.llm.openai_llm import OpenAILLM
    from tests.app.infrastructure.external.llm.test_resilient_llm import (
        ResilientLLMClient,
        _model,
    )

    primary, fallback = _model("primary"), _model("fallback")
    clients = {m.id: OpenAILLM(m) for m in (primary, fallback)}
    for client in clients.values():
        client._client = MagicMock()
        client._client.chat.completions.create = AsyncMock()
    messages = [{"role": "user", "content": "hi"}]
    primary_payload = await _native_payload(lambda: clients["primary"].invoke(messages))
    fallback_payload = await _native_payload(lambda: clients["fallback"].invoke(messages))
    assert context_digest(primary_payload) != context_digest(fallback_payload)
    transport = ReplayTransport(
        _cassette(
            _entry(0, primary_payload, rejection=CassetteRejection(status=429, code="rate_limit")),
            _entry(1, fallback_payload, response=_response("from fallback")),
        )
    )
    models = MagicMock()
    models.list_resolved_chat_models = AsyncMock(return_value=[primary, fallback])
    resilient = ResilientLLMClient(clients["primary"], primary, inference_model_service=models)
    guard = _Guard()
    with (
        patch.object(
            resilient._model_client_factory, "create_model_client", return_value=clients["fallback"]
        ),
        dispatch_context(guard, None),
        replay_transport_context(transport),
    ):
        result = await resilient.invoke(messages)
    assert result["content"] == "from fallback"
    assert transport.consumed == 2
    assert resilient.active_model.id == "fallback"
    assert transport.real_sends == 0
    for client in clients.values():
        client._client.chat.completions.create.assert_not_called()
    # The rejection settles as a conclusive rejection, the fallback as a send.
    assert guard.completed == [("permit-1", None, {"status": 429, "code": "rate_limit"})]
    assert [sent[0] for sent in guard.sent] == ["permit-2"]


@pytest.mark.asyncio
async def test_rejection_is_http_status_error_compatible():
    transport = ReplayTransport(
        _cassette(_entry(0, PAYLOAD, rejection=CassetteRejection(status=429, code="rate_limit")))
    )
    with pytest.raises(httpx.HTTPStatusError) as e:
        await transport.replay(PAYLOAD, provider="openai")
    assert e.value.response.status_code == 429
    assert "429" in str(e.value)
    assert transport.consumed == 1
    assert transport.real_sends == 0


@pytest.mark.asyncio
async def test_guard_before_send_still_runs_during_replay():
    transport = ReplayTransport(_cassette(_entry(0, PAYLOAD, response=_response())))
    guard, send = _Guard(), AsyncMock()
    with dispatch_context(guard, None), replay_transport_context(transport):
        await physical_send(send, PAYLOAD, provider="openai")
    assert guard.before == [PAYLOAD]
    send.assert_not_called()
    assert transport.real_sends == 0


def test_incomplete_cassette_is_refused_up_front():
    gap = _entry(0, PAYLOAD, gap="capture_missing")
    with pytest.raises(ReplayMismatch, match="cassette_incomplete"):
        ReplayTransport(_cassette(gap))


@pytest.mark.asyncio
async def test_ordinals_are_consumed_within_the_logical_identity_and_reported():
    other = {**PAYLOAD, "model": "n"}
    consumed = []

    async def on_consume(entry):
        consumed.append(entry.ordinal)

    cassette = _cassette(
        _entry(0, PAYLOAD, logical="model:0", response=_response("zero")),
        _entry(1, other, logical="model:1", response=_response("one")),
    )
    transport = ReplayTransport(cassette, on_consume=on_consume, logical_identity="model:1")
    assert (await transport.replay(other, provider="openai"))["choices"][0]["message"][
        "content"
    ] == "one"
    assert consumed == [1]
    with pytest.raises(ReplayMismatch) as e:
        await transport.replay(other, provider="openai")
    assert e.value.reason == "cassette_exhausted"
    assert transport.real_sends == 0


@pytest.mark.asyncio
async def test_openai_streaming_caller_replays_a_minimal_chunk_sequence():
    from app.infrastructure.external.llm.openai_llm import OpenAILLM

    llm = OpenAILLM(resolved_chat_model(model_name="m"))
    llm._client = MagicMock()
    llm._client.chat.completions.create = AsyncMock()
    messages = [{"role": "user", "content": "hi"}]

    async def drain():
        return [chunk async for chunk in llm.stream_invoke(messages)]

    payload = await _native_payload(drain)
    call = {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    transport = ReplayTransport(
        _cassette(_entry(0, payload, response=_response("streamed", tool_calls=(call,))))
    )
    guard = _Guard()
    with dispatch_context(guard, None), replay_transport_context(transport):
        chunks = await drain()
    llm._client.chat.completions.create.assert_not_called()
    assert {"content": "streamed"} in chunks
    assert any(c.get("tool_calls", [{}])[0].get("id") == "c1" for c in chunks)
    assert {"finish_reason": "stop"} in chunks
    assert chunks[-1]["usage"]["prompt_tokens"] == 3
    [(_, usage, _, response)] = guard.sent
    assert usage["latency"]["ttft_ms"] is None
    assert response["content"] == "streamed"
    assert transport.real_sends == 0


@pytest.mark.parametrize("provider", ["anthropic", "gemini"])
@pytest.mark.asyncio
async def test_http_adapters_replay_invoke_and_stream(provider):
    from app.infrastructure.external.llm.anthropic_llm import AnthropicLLM
    from app.infrastructure.external.llm.gemini_llm import GeminiLLM

    cls, enum = {
        "anthropic": (AnthropicLLM, InferenceProvider.ANTHROPIC),
        "gemini": (GeminiLLM, InferenceProvider.GEMINI),
    }[provider]
    llm = cls(resolved_chat_model(provider=enum, model_name="m", base_url="https://x.test"))
    llm._client = MagicMock()
    llm._client.post = AsyncMock()
    llm._client.stream = MagicMock()
    messages = [{"role": "user", "content": "hi"}]

    async def drain():
        return [chunk async for chunk in llm.stream_invoke(messages)]

    invoke_payload = await _native_payload(lambda: llm.invoke(messages))
    stream_payload = await _native_payload(drain)
    tool = (
        {"id": "t1", "name": "f", "input": {"q": 1}}
        if provider == "anthropic"
        else {"name": "f", "args": {"q": 1}}
    )
    response = _response("hello", tool_calls=(tool,))
    transport = ReplayTransport(
        _cassette(
            _entry(0, invoke_payload, provider=provider, response=response),
            _entry(1, stream_payload, provider=provider, response=response),
        )
    )
    guard = _Guard()
    with dispatch_context(guard, None), replay_transport_context(transport):
        message = await llm.invoke(messages)
        chunks = await drain()
    llm._client.post.assert_not_called()
    llm._client.stream.assert_not_called()
    assert message["content"] == "hello"
    assert message["tool_calls"][0]["function"]["name"] == "f"
    assert {"content": "hello"} in chunks
    assert any(c.get("tool_calls") for c in chunks)
    assert len(guard.sent) == 2
    assert transport.consumed == 2
    assert all(sent[1]["latency"]["ttft_ms"] is None for sent in guard.sent)
    assert transport.real_sends == 0


@pytest.mark.asyncio
async def test_anthropic_rejection_replays_as_rejected_response_for_prompt_cache_retry():
    from app.infrastructure.external.llm.anthropic_llm import AnthropicLLM

    llm = AnthropicLLM(
        resolved_chat_model(
            provider=InferenceProvider.ANTHROPIC, model_name="m", base_url="https://x.test"
        )
    )
    llm._client = MagicMock()
    llm._client.post = AsyncMock()
    payload = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8}
    retry = llm._fallback_payload_without_prompt_cache(payload)
    transport = ReplayTransport(
        _cassette(
            _entry(
                0,
                payload,
                provider="anthropic",
                rejection=CassetteRejection(status=400, code="invalid_request_error"),
            ),
            _entry(1, retry, provider="anthropic", response=_response("ok")),
        )
    )
    with dispatch_context(_Guard(), None), replay_transport_context(transport):
        response = await llm._post_messages(payload)
    assert response.status_code == 200
    assert response.json()["content"][0]["text"] == "ok"
    assert transport.consumed == 2
    assert transport.real_sends == 0
    llm._client.post.assert_not_called()


class _Authority:
    def __init__(self, binding, manifest, cassette, dispatches=()):
        self._binding, self.manifest, self.cassette = binding, manifest, cassette
        self.dispatches = list(dispatches)
        self.cases = {}

    async def binding(self, run):
        return self._binding

    def open(self, context):
        from contextlib import asynccontextmanager

        outer = self

        @asynccontextmanager
        async def _open():
            async def replay_case(scope, result_id):
                return outer.cases.get(str(result_id))

            repo = SimpleNamespace(
                cassette=AsyncMock(return_value=outer.cassette),
                dispatches_for_run=AsyncMock(return_value=outer.dispatches),
                replay_case=replay_case,
            )
            yield SimpleNamespace(
                scope="scope",
                manifest=outer.manifest,
                repo=repo,
                admission=(outer._binding or {}).get("admission") or {},
            )

        return _open()


def _runtime(binding, cassette, *, cassette_id="c"):
    from app.application.evaluation.replay_runtime import ReplayRuntime
    from app.domain.evaluation.cassette import cassette_digest

    manifest = SimpleNamespace(
        cassette_id=cassette_id,
        cassette_digest=cassette_digest(cassette) if cassette_id else None,
        source_run_id=uuid4(),
    )
    rows = [{"native_payload_digest": context_digest(PAYLOAD), "request": {"model": "m"}}]
    return ReplayRuntime(
        _Authority(binding, manifest, cassette, rows), objects=None, source_factory=None
    )


RUN_ID = uuid4()


def _run_context():
    return SimpleNamespace(
        run=SimpleNamespace(run_id=RUN_ID, source_entity_type="evaluation_recorded_case")
    )


def _model_request(round_index=0, attempt=0, *, generation=0):
    from app.application.execution.decisions.base import activity_identity

    state = SimpleNamespace(run_id=RUN_ID, retry_generation=generation)
    return SimpleNamespace(
        activity_id=activity_identity(state, f"model:{round_index}", attempt=attempt),
        generation=generation,
        input_payload={"round": round_index},
    )


@pytest.mark.asyncio
async def test_runtime_transport_only_for_replay_full_bindings():
    cassette = _cassette(_entry(0, PAYLOAD, response=_response()))
    context, request = _run_context(), _model_request()
    production = SimpleNamespace(run=SimpleNamespace(run_id=RUN_ID, source_entity_type="session"))
    assert await _runtime(None, cassette).transport(production, request=request) is None
    with pytest.raises(ReplayMismatch, match="replay_binding_missing"):
        await _runtime(None, cassette).transport(context, request=request)
    assert await _runtime({"admission": {}}, cassette).transport(context, request=request) is None
    transport = await _runtime({"admission": {"replay_full": True}}, cassette).transport(
        context, request=request
    )
    assert isinstance(transport, ReplayTransport)
    assert transport.requests == {context_digest(PAYLOAD): {"model": "m"}}
    assert transport.real_sends == 0


@pytest.mark.asyncio
async def test_runtime_transport_fails_closed_on_missing_or_changed_cassette():
    cassette = _cassette(_entry(0, PAYLOAD, response=_response()))
    context, request = _run_context(), _model_request()
    with pytest.raises(ReplayMismatch, match="cassette_missing"):
        await _runtime({"admission": {"replay_full": True}}, cassette, cassette_id=None).transport(
            context, request=request
        )
    with pytest.raises(ReplayMismatch, match="cassette_changed"):
        await _runtime(
            {"admission": {"replay_full": True, "cassette_digest": "0" * 64}}, cassette
        ).transport(context, request=request)
    forged = SimpleNamespace(**{**vars(request), "activity_id": uuid4()})
    with pytest.raises(ReplayMismatch, match="call_identity_unverified"):
        await _runtime({"admission": {"replay_full": True}}, cassette).transport(
            context, request=forged
        )


@pytest.mark.asyncio
async def test_activity_retry_replays_its_own_attempt_entries():
    # Recorded: attempt 0 rejected, the Activity retried, attempt 1 succeeded with
    # the same native payload. Each replayed attempt sees only its own sends.
    rejected = _entry(0, PAYLOAD, rejection=CassetteRejection(status=429, code="rate_limit"))
    succeeded = _entry(1, PAYLOAD, response=_response("second attempt")).model_copy(
        update={"attempt": 1, "fallback_ordinal": 0}
    )
    runtime = _runtime({"admission": {"replay_full": True}}, _cassette(rejected, succeeded))
    send, guard = AsyncMock(), _Guard()

    retry = await runtime.transport(_run_context(), request=_model_request(attempt=1))
    with dispatch_context(guard, None), replay_transport_context(retry):
        resp = await physical_send(send, PAYLOAD, provider="openai")
    assert resp.choices[0].message.content == "second attempt"
    assert retry.consumed == 1
    assert retry.real_sends == 0

    first = await runtime.transport(_run_context(), request=_model_request(attempt=0))
    with replay_transport_context(first), pytest.raises(httpx.HTTPStatusError):
        await physical_send(send, PAYLOAD, provider="openai")
    assert first.real_sends == 0
    send.assert_not_called()


class _ReplayRuntime:
    def __init__(self, transport):
        self._transport, self.rounds = transport, []

    async def transport(self, context, *, request):
        self.rounds.append(request.input_payload.get("round"))
        return self._transport


class _WireClient:
    """Sends through the real transport and, like adapters, wraps provider errors."""

    def __init__(self, payload):
        self.payload, self.send = payload, AsyncMock()

    async def invoke(self, messages, tools=None):
        from app.domain.errors import ServerRequestsError

        try:
            response = await physical_send(self.send, self.payload, provider="openai")
        except ValueError as error:
            raise ServerRequestsError(f"调用LLM失败: {error}") from error
        return {"content": response.choices[0].message.content, "tool_calls": []}


def _model_call(client, runtime):
    from app.application.execution.activities.model_call import ModelCallActivityHandler
    from tests.app.application.execution.test_conversation_activities import (
        Catalog,
        Models,
        Objects,
    )

    return ModelCallActivityHandler(
        objects=Objects(),
        models=Models(),
        tools=Catalog(),
        client_factory=lambda *args, **kwargs: client,
        replay_runtime=runtime,
    )


@pytest.mark.asyncio
async def test_model_call_activity_replays_inside_its_dispatch_context():
    from tests.app.application.execution.test_conversation_activities import CONTEXT, request

    transport = ReplayTransport(_cassette(_entry(0, PAYLOAD, response=_response("replayed"))))
    runtime, client = _ReplayRuntime(transport), _WireClient(PAYLOAD)
    outcome = await _model_call(client, runtime).execute(
        request("model.call", input_payload={"allow_tools": False, "round": 0}), CONTEXT
    )
    assert outcome.status == "succeeded"
    assert runtime.rounds == [0]
    assert transport.consumed == 1
    client.send.assert_not_called()
    assert transport.real_sends == 0


@pytest.mark.asyncio
async def test_model_call_activity_keeps_wrapped_mismatch_fatal():
    from tests.app.application.execution.test_conversation_activities import CONTEXT, request

    transport = ReplayTransport(_cassette(_entry(0, PAYLOAD, response=_response())))
    client = _WireClient({**PAYLOAD, "model": "changed"})
    with pytest.raises(ReplayMismatch) as e:
        await _model_call(client, _ReplayRuntime(transport)).execute(
            request("model.call", input_payload={"allow_tools": False, "round": 0}), CONTEXT
        )
    assert e.value.reason == "cassette_payload_mismatch"
    client.send.assert_not_called()
    assert transport.real_sends == 0


@pytest.mark.asyncio
async def test_runtime_transport_refuses_retry_generations():
    cassette = _cassette(_entry(0, PAYLOAD, response=_response()))
    runtime = _runtime({"admission": {"replay_full": True}}, cassette)
    with pytest.raises(ReplayMismatch, match="replay_generation_unsupported"):
        await runtime.transport(_run_context(), request=_model_request(generation=1))


@pytest.mark.asyncio
async def test_recorded_case_model_call_without_binding_fails_closed():
    from tests.app.application.execution.test_conversation_activities import CONTEXT, request

    cassette = _cassette(_entry(0, PAYLOAD, response=_response()))
    runtime = _runtime(None, cassette)
    run = CONTEXT.run.model_copy(update={"source_entity_type": "evaluation_recorded_case"})
    client = _WireClient(PAYLOAD)
    with pytest.raises(ReplayMismatch, match="replay_binding_missing"):
        await _model_call(client, runtime).execute(
            request("model.call", input_payload={"allow_tools": False, "round": 0}),
            CONTEXT.model_copy(update={"run": run}),
        )
    client.send.assert_not_called()


# ---------------------------------------------------------------------------
# Multi-case replay_full: one chain per dataset case, selected by the Run's case.


def _case_payload(case_key):
    return {**PAYLOAD, "messages": [{"role": "user", "content": f"question {case_key}"}]}


def _chained(*case_keys):
    return _cassette(
        *(
            _entry(i, _case_payload(key), response=_response(f"answer {key}")).model_copy(
                update={"fallback_ordinal": 0, "case_key": key}
            )
            for i, key in enumerate(case_keys)
        )
    )


def test_unchained_cassette_digest_and_body_are_unchanged_by_case_fields():
    from app.domain.evaluation.cassette import cassette_digest
    from app.domain.evaluation.configuration import digest

    cassette = _cassette(_entry(0, PAYLOAD, response=_response()))
    body = cassette.model_dump(mode="json")
    assert "case_key" not in body["entries"][0]
    assert "repetition" not in body["entries"][0]
    # Same digest as the pre-chain serialization (no new keys in the hashed body).
    assert cassette_digest(cassette) == digest(body)
    assert ModelCassette.model_validate(body) == cassette
    chained = _chained("a")
    assert chained.model_dump(mode="json")["entries"][0]["case_key"] == "a"
    assert cassette_digest(chained) != cassette_digest(
        chained.model_copy(
            update={"entries": (chained.entries[0].model_copy(update={"case_key": "b"}),)}
        )
    )


def test_cassette_refuses_mixed_chains_and_orphan_repetitions():
    with pytest.raises(ValueError, match="mixes case chains"):
        _cassette(
            _entry(0, PAYLOAD, response=_response()),
            _entry(1, PAYLOAD, response=_response()).model_copy(update={"case_key": "a"}),
        )
    with pytest.raises(ValueError, match="repetition requires a case key"):
        _entry(0, PAYLOAD, response=_response(), repetition=1)


def test_chain_prefers_exact_repetition_then_the_case_chain():
    base = _entry(0, PAYLOAD, response=_response("any")).model_copy(update={"case_key": "a"})
    second = _entry(1, PAYLOAD, response=_response("rep 1")).model_copy(
        update={"case_key": "a", "repetition": 1, "fallback_ordinal": 0}
    )
    cassette = _cassette(base, second)
    assert cassette.chain("a", 1) == (second,)
    assert cassette.chain("a", 0) == (base,)
    assert cassette.chain("a", None) == (base,)
    assert cassette.chain("b", 0) == ()
    assert cassette.chain(None, None) == ()


@pytest.mark.asyncio
async def test_each_case_replays_its_own_chain_from_its_first_entry():
    cassette = _chained("fact", "negative", "approval")
    for key in ("fact", "negative", "approval"):
        transport = ReplayTransport(
            cassette, logical_identity="model:0", attempt=0, case_key=key, repetition=0
        )
        send, guard = AsyncMock(), _Guard()
        with dispatch_context(guard, None), replay_transport_context(transport):
            resp = await physical_send(send, _case_payload(key), provider="openai")
        send.assert_not_called()
        assert resp.choices[0].message.content == f"answer {key}"
        assert transport.real_sends == 0


def test_chained_cassette_fails_closed_for_an_unknown_or_missing_case():
    cassette = _chained("fact")
    for case_key in ("other", None):
        with pytest.raises(ReplayMismatch, match="cassette_case_unknown"):
            ReplayTransport(cassette, logical_identity="model:0", attempt=0, case_key=case_key)


@pytest.mark.asyncio
async def test_runtime_selects_the_chain_of_the_admitted_batch_result():
    cassette = _chained("fact", "negative")
    result = uuid4()
    binding = {"admission": {"replay_full": True, "source_entity_id": f"{result}:0"}}
    runtime = _runtime(binding, cassette)
    runtime.authority.cases[str(result)] = ("negative", 0)
    transport = await runtime.transport(_run_context(), request=_model_request())
    send, guard = AsyncMock(), _Guard()
    with dispatch_context(guard, None), replay_transport_context(transport):
        resp = await physical_send(send, _case_payload("negative"), provider="openai")
    assert resp.choices[0].message.content == "answer negative"
    # A result without a case row, or an unparsable source, never borrows a chain.
    runtime.authority.cases.clear()
    with pytest.raises(ReplayMismatch, match="cassette_case_unknown"):
        await runtime.transport(_run_context(), request=_model_request())
    broken = _runtime({"admission": {"replay_full": True, "source_entity_id": "x"}}, cassette)
    with pytest.raises(ReplayMismatch, match="cassette_case_unknown"):
        await broken.transport(_run_context(), request=_model_request())


def test_join_case_chains_renumbers_and_refuses_duplicates_or_unstamped():
    from app.application.evaluation.trajectory_builder import join_case_chains

    first, second = _chained("fact"), _chained("negative")
    joined = join_case_chains(uuid4(), [first, second])
    assert [(e.ordinal, e.case_key) for e in joined.entries] == [(0, "fact"), (1, "negative")]
    with pytest.raises(ValueError, match="cassette_chain_duplicate"):
        join_case_chains(uuid4(), [first, _chained("fact")])
    with pytest.raises(ValueError, match="cassette_chain_unstamped"):
        join_case_chains(uuid4(), [_cassette(_entry(0, PAYLOAD, response=_response()))])


def _decision(tier, outcome):
    from app.domain.services.policy.model import PolicyDecision

    return PolicyDecision(
        outcome=outcome,
        tier=tier,
        reason=None,
        matched_policy_ids=(),
        policy_revision_digest="current",
        policy_input_digest="0" * 64,
        self_approval_permitted=False,
    )


def _policy_manifest():
    from app.domain.evaluation.recording import RecordedPolicyDecision
    from app.domain.services.policy.model import RiskTier

    def slot(tool, tier):
        return SimpleNamespace(
            tool=tool,
            policy_decision=RecordedPolicyDecision(tier=tier, policy_revision_digest="rev"),
        )

    return SimpleNamespace(slots=(slot("read_file", RiskTier.T0), slot("mcp_mail", RiskTier.T2)))


@pytest.mark.asyncio
async def test_replay_policy_is_the_current_verdict_checked_against_the_recorded_one():
    from app.application.evaluation.replay_runtime import _drift_checked_policy
    from app.domain.services.policy.model import RiskTier

    current = {"read_file": _decision(RiskTier.T0, "allow")}

    async def live(subject, contract, arguments):
        return current[contract.name]

    evaluate = _drift_checked_policy(_policy_manifest(), live)
    # Same verdict as recorded: the CURRENT decision is returned (never a copy).
    assert await evaluate(None, SimpleNamespace(name="read_file"), {}) is current["read_file"]
    # A policy that now denies (or merely re-tiers) a recorded tool is a drift.
    for decision in (_decision(RiskTier.T3, "deny"), _decision(RiskTier.T1, "require_approval")):
        current["read_file"] = decision
        with pytest.raises(ReplayMismatch, match="policy_drift") as caught:
            await evaluate(None, SimpleNamespace(name="read_file"), {})
        assert caught.value.detail["recorded"] == ["T0"]
    # A tool without a recorded decision keeps the current verdict (its call has no
    # recorded slot to replay and fails closed there).
    current["search_web"] = _decision(RiskTier.T0, "allow")
    assert (await evaluate(None, SimpleNamespace(name="search_web"), {})).outcome == "allow"


def _catalog_runtime(admission):
    from app.application.evaluation.replay_runtime import ReplayRuntime
    from app.domain.execution.tool_contract import RecordedContract
    from app.domain.services.tools.capability_policy import CLARIFICATION_INTERACTIVE, CODE_READ

    contracts = tuple(
        RecordedContract(
            name=name,
            pack=pack,
            schema_body={"type": "function", "function": {"name": name}},
            policy=policy,
            binding_revision="r",
            authority_revision="r",
        )
        for name, pack, policy in (
            ("read_file", "file", CODE_READ),
            ("ask_user", "ask_user", CLARIFICATION_INTERACTIVE),
        )
    )
    manifest = SimpleNamespace(id=uuid4(), contracts=contracts, catalog_fingerprint="fp", slots=())
    captured = []

    class Authority:
        def open(self, context):
            from contextlib import asynccontextmanager

            @asynccontextmanager
            async def _open():
                yield SimpleNamespace(
                    scope=SimpleNamespace(model_dump=lambda mode: {"user_id": "u"}),
                    manifest=manifest,
                    admission={"tool_names": ["read_file", "ask_user"], **admission},
                )

            return _open()

        def uow_factory(self):
            from contextlib import asynccontextmanager

            @asynccontextmanager
            async def _uow():
                async def capture(*args):
                    captured.append(args)

                async def commit():
                    return None

                yield SimpleNamespace(
                    evaluation_recording=SimpleNamespace(capture=capture), commit=commit
                )

            return _uow()

    authority = Authority()
    authority.manifest = manifest
    return ReplayRuntime(authority, None, None), captured


@pytest.mark.asyncio
async def test_recorded_mode_catalog_is_unchanged_and_only_replay_full_gets_the_fills():
    context = SimpleNamespace(
        run=SimpleNamespace(run_id=RUN_ID, owner_scope="scope"), activity_id=uuid4()
    )
    from app.domain.execution.tool_contract import execution_contract

    runtime, captured = _catalog_runtime({})
    recorded = await runtime.definitions(context)
    by_name = {d.name: d for d in recorded.definitions}
    # recorded mode (live model + recorded tools): the pre-replay_full catalog, with
    # each recorded contract and a clarification tool's feedback parameter.
    for contract in runtime.authority.manifest.contracts:
        assert by_name[contract.name].contract == execution_contract(contract)
    assert by_name["ask_user"].approval_feedback_param == "resolved_choice"
    assert by_name["ask_user"].approval_kind == "clarification"
    assert by_name["read_file"].approval_feedback_param is None
    # ...but none of the replay_full fills.
    assert recorded.authority is None
    assert recorded.policy is None
    assert captured == []
    runtime, captured = _catalog_runtime({"replay_full": True, "config_fingerprint": "c"})
    full = await runtime.definitions(context)
    assert [d.model_dump() for d in full.definitions] == [
        d.model_dump() for d in recorded.definitions
    ]
    assert full.authority["authorization_epoch"]
    assert full.policy is not None
    assert len(captured) == 1


@pytest.mark.asyncio
async def test_unprojected_parent_step_defers_instead_of_failing():
    from app.application.evaluation.replay_runtime import ReplayRuntime, ReplaySourceNotProjected
    from app.application.execution.activity_worker import DEFAULT_INFRASTRUCTURE_ERRORS
    from app.application.execution.decisions.base import activity_identity
    from app.domain.services.tools.capability_policy import CODE_READ

    state = SimpleNamespace(run_id=RUN_ID, retry_generation=0)
    call = {"name": "read_file", "call_id": "call_1", "arguments": {}}
    request = SimpleNamespace(
        activity_id=activity_identity(state, "tool:0:0:call_1"),
        generation=0,
        input_payload={"tool_call": call, "round": 0},
    )
    contract = SimpleNamespace(name="read_file", policy=CODE_READ)
    pages = [SimpleNamespace(items=[])]  # the projector has not caught up yet

    class Authority:
        def open(self, context):
            from contextlib import asynccontextmanager

            @asynccontextmanager
            async def _open():
                yield SimpleNamespace(
                    scope="scope",
                    authorization=None,
                    admission={"tool_names": ["read_file"]},
                    manifest=SimpleNamespace(contracts=(contract,)),
                )

            return _open()

        async def approve(self, *args, **kwargs):
            return None

    class Views:
        async def list_steps(self, *args, **kwargs):
            return pages[-1]

    runtime = ReplayRuntime(Authority(), None, lambda auth: SimpleNamespace(views=Views()))
    context = SimpleNamespace(run=SimpleNamespace(run_id=RUN_ID))
    with pytest.raises(ReplaySourceNotProjected) as caught:
        await runtime.tool(request, context)
    # A TimeoutError: the activity worker defers the claim (no attempt consumed),
    # it never settles a REPLAY_MISMATCH failure.
    assert isinstance(caught.value, DEFAULT_INFRASTRUCTURE_ERRORS)
    assert not isinstance(caught.value, ReplayMismatch)
    # A forged Activity identity never waits: it fails before any projection read.
    forged = SimpleNamespace(**{**vars(request), "activity_id": uuid4()})
    with pytest.raises(ReplayMismatch, match="call_identity_unverified"):
        await runtime.tool(forged, context)


@pytest.mark.asyncio
async def test_cases_with_identical_first_payloads_each_replay_their_own_chain():
    # Same native payload (hence digest) in both cases: selection is by case, never
    # by the first matching digest.
    first = _entry(0, PAYLOAD, response=_response("answer a")).model_copy(
        update={"fallback_ordinal": 0, "case_key": "a"}
    )
    second = _entry(1, PAYLOAD, response=_response("answer b")).model_copy(
        update={"fallback_ordinal": 0, "case_key": "b"}
    )
    assert first.native_payload_digest == second.native_payload_digest
    cassette = _cassette(first, second)
    for key in ("b", "a"):
        transport = ReplayTransport(cassette, logical_identity="model:0", attempt=0, case_key=key)
        send, guard = AsyncMock(), _Guard()
        with dispatch_context(guard, None), replay_transport_context(transport):
            resp = await physical_send(send, PAYLOAD, provider="openai")
        assert resp.choices[0].message.content == f"answer {key}"
        assert transport.last.case_key == key
