"""model.call streaming: handler contract plus the three real provider adapters."""

import asyncio
import hashlib
import json
from datetime import UTC, datetime

import httpx
import openai
import pydantic
import pytest

from app.application.execution.activities import model_call
from app.application.execution.activities.model_call import (
    ModelCallActivityHandler,
    _provider_server_error,
)
from app.application.execution.progress import ActivityProgressRecord
from app.application.ports.inference_dispatch import current_dispatch
from app.domain.errors import ServerRequestsError
from app.domain.runtime_policy import ExecutionPolicy
from app.domain.runtime_policy.execution import AgentExecutionPolicy
from app.infrastructure.execution.postgres_progress_sink import progress_payload
from tests.app.application.execution.test_conversation_activities import (
    CONTEXT,
    Catalog,
    Models,
    Objects,
    TokenUsage,
    request,
)
from tests.app.execution_test_support import run_execution_context_for
from tests.app.infrastructure.external.llm.inference_model_factory import resolved_chat_model

PROVIDERS = ["openai", "anthropic", "gemini"]
SECRET_CHUNKS = ["你好", " sk-ABCDEF0123456789", "！"]
WRITE_ARGS = ['{"filepath": "/work/r', 'eport.md", "content": "PRIVATE-ARG"}']


class StreamClient:
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = self.stream_closed = self.invoked = 0
        self.contexts = []
        self.tools = []

    async def invoke(self, messages, tools=None):
        self.invoked += 1
        return {"content": "default", "tool_calls": []}

    async def stream_invoke(self, messages, tools=None):
        self.tools.append(tools)
        try:
            for chunk in self.chunks:
                self.contexts.append(current_dispatch.get())
                if isinstance(chunk, BaseException):
                    raise chunk
                yield chunk
        finally:
            self.stream_closed += 1

    async def aclose(self):
        self.closed += 1


def setup(
    chunks=None,
    *,
    client=None,
    enabled=True,
    source="session",
    family="ask",
    ack=True,
    policy=None,
):
    objects, usage, reports = Objects(), TokenUsage(), []
    client = client if client is not None else StreamClient(chunks)
    run = run_execution_context_for(family, policy=policy).model_copy(
        update={"source_entity_type": source}
    )

    async def progress(payload):
        # Validation used by the real worker, not a permissive list-append sink.
        record = ActivityProgressRecord(
            run_id=run.run_id,
            activity_id=request("model.call").activity_id,
            generation=0,
            claim_generation=1,
            sequence=len(reports) + 1,
            owner_user_id="user-1",
            team_id=None,
            occurred_at=datetime.now(UTC),
            **payload,
        )
        reports.append(record)
        return ack

    handler = ModelCallActivityHandler(
        objects=objects,
        models=Models(),
        tools=Catalog(),
        token_usage=usage,
        client_factory=lambda *a, **k: client,
        text_stream=enabled,
    )
    context = CONTEXT.model_copy(update={"run": run, "report_progress": progress})
    return handler, context, objects, client, usage, reports


# --- controlled provider fixtures (real adapters, mocked HTTP transport) ---------


def _sse(events, *, done=False):
    body = "".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events)
    return (body + ("data: [DONE]\n\n" if done else "")).encode()


def _openai_body(texts, calls, finish=None):
    base = {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "m"}

    def chunk(delta, finish=None):
        return {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    events = [chunk({"role": "assistant", "content": text}) for text in texts]
    for index, (call_id, name, pieces) in enumerate(calls):
        head = {"index": index, "id": call_id, "type": "function"}
        events.append(
            chunk({"tool_calls": [{**head, "function": {"name": name, "arguments": ""}}]})
        )
        events += [
            chunk({"tool_calls": [{"index": index, "function": {"arguments": piece}}]})
            for piece in pieces
        ]
    events.append(chunk({}, finish or ("tool_calls" if calls else "stop")))
    usage = {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
    events.append({**base, "choices": [], "usage": usage})
    return _sse(events, done=True)


def _anthropic_body(texts, calls, finish=None):
    start = {"model": "m", "usage": {"input_tokens": 3, "output_tokens": 0}}
    events = [
        {"type": "message_start", "message": start},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    ]
    events += [
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}
        for text in texts
    ]
    events.append({"type": "content_block_stop", "index": 0})
    for index, (call_id, name, pieces) in enumerate(calls, start=1):
        block = {"type": "tool_use", "id": call_id, "name": name, "input": {}}
        events.append({"type": "content_block_start", "index": index, "content_block": block})
        events += [
            {
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "input_json_delta", "partial_json": piece},
            }
            for piece in pieces
        ]
        events.append({"type": "content_block_stop", "index": index})
    stop = finish or ("tool_use" if calls else "end_turn")
    events.append(
        {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 4}}
    )
    events.append({"type": "message_stop"})
    return _sse(events)


def _gemini_body(texts, calls, finish=None):
    def candidate(parts, **extra):
        return {"candidates": [{"index": 0, "content": {"role": "model", "parts": parts}, **extra}]}

    events = [candidate([{"text": text}]) for text in texts]
    events += [
        candidate([{"functionCall": {"name": name, "args": json.loads("".join(pieces))}}])
        for _call_id, name, pieces in calls
    ]
    final = candidate([], finishReason=finish or "STOP")
    final["usageMetadata"] = {
        "promptTokenCount": 3,
        "candidatesTokenCount": 4,
        "totalTokenCount": 7,
    }
    events.append(final)
    return _sse(events)


_BODIES = {"openai": _openai_body, "anthropic": _anthropic_body, "gemini": _gemini_body}
_USAGE = {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
_INVOKE_BODIES = {
    "openai": lambda text, finish: {
        "id": "c1",
        "object": "chat.completion",
        "created": 0,
        "model": "m",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": finish or "stop",
            }
        ],
        "usage": _USAGE,
    },
    "anthropic": lambda text, finish: {
        "model": "m",
        "content": [{"type": "text", "text": text}],
        "stop_reason": finish or "end_turn",
        "usage": {"input_tokens": 3, "output_tokens": 4},
    },
    "gemini": lambda text, finish: {
        "candidates": [
            {
                "index": 0,
                "content": {"role": "model", "parts": [{"text": text}]},
                "finishReason": finish or "STOP",
            }
        ],
        "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 4, "totalTokenCount": 7},
    },
}


async def stream_fixture(
    provider, *, chunks=(), calls=(), status=200, seen=None, finish=None, stream=True
):
    from app.domain.models.inference import InferenceProvider
    from app.infrastructure.external.llm.anthropic_llm import AnthropicLLM
    from app.infrastructure.external.llm.gemini_llm import GeminiLLM
    from app.infrastructure.external.llm.openai_llm import OpenAILLM

    body = (
        _BODIES[provider](list(chunks), list(calls), finish)
        if stream
        else json.dumps(_INVOKE_BODIES[provider]("".join(chunks), finish)).encode()
    )
    content_type = "text/event-stream" if stream else "application/json"

    def handle(http_request):
        if seen is not None:
            seen.append(json.loads(http_request.content))
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "upstream says no"}})
        return httpx.Response(200, content=body, headers={"content-type": content_type})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    if provider == "openai":
        llm = OpenAILLM(resolved_chat_model(base_url="https://x.test/v1"))
        await llm._client.close()
        llm._client = openai.AsyncOpenAI(
            base_url="https://x.test/v1", api_key="k", max_retries=0, http_client=http
        )
        return llm
    cls, enum = {
        "anthropic": (AnthropicLLM, InferenceProvider.ANTHROPIC),
        "gemini": (GeminiLLM, InferenceProvider.GEMINI),
    }[provider]
    llm = cls(resolved_chat_model(provider=enum, base_url="https://x.test"))
    await llm._client.aclose()
    llm._client = http
    return llm


def result_digest(objects):
    content = objects.written[0][1]["message"]["content"]
    return hashlib.sha256(content.encode()).hexdigest()


# --- P3-04 acceptance ---------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", PROVIDERS)
async def test_p3_a09_text_delta_ordered_sanitized_and_digest_matches(provider):
    client = await stream_fixture(provider, chunks=SECRET_CHUNKS)
    handler, context, objects, _client, usage, reports = setup(client=client, family="agent")
    outcome = await handler.execute(request("model.call"), context)
    assert outcome.status == "succeeded"
    progress = [progress_payload(record) for record in reports]
    deltas = [p for p in progress if p["kind"] == "text_delta"]
    assert [p["seq"] for p in deltas] == [0, 1, 2]
    assert "sk-ABCDEF" not in "".join(p["text"] for p in deltas)
    assert hashlib.sha256("".join(SECRET_CHUNKS).encode()).hexdigest() == result_digest(objects)
    assert progress[-1]["message"] == "Model response complete"
    assert usage.records[0]["completion_tokens"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", PROVIDERS)
async def test_p3_tool_call_deltas_not_emitted_only_started_summary(provider):
    seen = []
    client = await stream_fixture(
        provider,
        chunks=["我来写"],
        calls=[("call-9", "write_file", WRITE_ARGS)],
        seen=seen,
    )
    handler, context, _objects, _client, _usage, reports = setup(client=client, family="agent")
    outcome = await handler.execute(
        request("model.call", input_payload={"allow_tools": True}), context
    )
    assert outcome.status == "succeeded"
    [call] = outcome.decision_data["tool_calls"]
    assert call["name"] == "write_file"
    assert call["arguments"] == {"filepath": "/work/report.md", "content": "PRIVATE-ARG"}
    progress = [progress_payload(record) for record in reports]
    started = [p for p in progress if p["kind"] == "tool_calls_started"]
    assert [p["message"] for p in started] == ["write_file"]
    assert [p["text"] for p in progress if p["kind"] == "text_delta"] == ["我来写"]
    assert "PRIVATE-ARG" not in json.dumps(progress, ensure_ascii=False)
    assert "eport.md" not in json.dumps(progress, ensure_ascii=False)
    # The tool schema reached the provider through the streaming request.
    assert "write_file" in json.dumps(seen[0])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "finish"),
    [
        ("openai", "length"),
        ("openai", "content_filter"),
        ("anthropic", "max_tokens"),
        ("anthropic", "refusal"),
        ("gemini", "MAX_TOKENS"),
        ("gemini", "SAFETY"),
    ],
)
async def test_p3_truncated_finish_has_invoke_stream_parity(provider, finish):
    outcomes = {}
    for streamed in (False, True):
        client = await stream_fixture(
            provider, chunks=["半截", "回答"], finish=finish, stream=streamed
        )
        handler, context, objects, _client, _usage, _reports = setup(
            client=client, family="agent", enabled=streamed
        )
        outcome = await handler.execute(request("model.call"), context)
        outcomes[streamed] = (
            outcome.status,
            outcome.failure_code,
            objects.written[0][1]["message"]["content"] if objects.written else None,
        )
    assert outcomes[True] == outcomes[False]
    assert outcomes[True] == ("succeeded", None, "半截回答")


@pytest.mark.asyncio
async def test_p3_review_stream_over_one_mib_fails_bounded():
    chunks = [{"content": "x" * 4096}] * 257 + [{"finish_reason": "stop"}]
    handler, context, objects, client, usage, reports = setup(chunks)
    outcome = await handler.execute(request("model.call"), context)
    assert outcome.failure_code == "MODEL_STREAM_INVALID"
    assert len(reports) <= 257
    assert [r.seq for r in reports] == list(range(256))
    assert not objects.written
    assert not usage.records
    assert client.closed == client.stream_closed == 1


@pytest.mark.asyncio
async def test_p3_non_string_content_fails_and_stops_sending():
    chunks = [{"content": "ok"}, {"content": 7}, {"content": "never"}, {"finish_reason": "stop"}]
    handler, context, objects, client, _usage, reports = setup(chunks)
    outcome = await handler.execute(request("model.call"), context)
    assert outcome.failure_code == "MODEL_STREAM_INVALID"
    assert [r.text for r in reports] == ["ok"]
    assert not objects.written
    assert client.stream_closed == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_p3_reasoning_summary_gated_by_policy(enabled):
    policy = ExecutionPolicy(agent=AgentExecutionPolicy(stream_reasoning_summary=enabled))
    chunks = [
        {"reasoning_content": "先想一下"},
        {"content": "答案"},
        {"finish_reason": "stop"},
    ]
    handler, context, objects, _client, _usage, reports = setup(
        chunks, family="agent", policy=policy
    )
    assert (await handler.execute(request("model.call"), context)).status == "succeeded"
    deltas = [(r.phase, r.seq, r.text) for r in reports if r.kind == "text_delta"]
    expected = [("model_response", 1, "答案")]
    if enabled:
        expected.insert(0, ("reasoning_summary", 0, "先想一下"))
    else:
        expected = [("model_response", 0, "答案")]
    assert deltas == expected
    # Reasoning never becomes the formal answer.
    assert objects.written[0][1]["message"]["content"] == "答案"


@pytest.mark.asyncio
async def test_p3_large_fragment_is_split_into_bounded_ordered_records():
    text = "y" * 10_000
    handler, context, objects, _client, _usage, reports = setup(
        [{"content": text}, {"content": "z"}, {"finish_reason": "stop"}]
    )
    assert (await handler.execute(request("model.call"), context)).status == "succeeded"
    deltas = [r for r in reports if r.kind == "text_delta"]
    assert [len(r.text) for r in deltas] == [4096, 4096, 1808, 1]
    assert [r.seq for r in deltas] == [0, 1, 2, 3]
    assert "".join(r.text for r in deltas) == objects.written[0][1]["message"]["content"]


class _Counter:
    def __init__(self):
        self.added = []

    def add(self, amount, attributes=None):
        self.added.append((amount, attributes))


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", [True, False])
async def test_p3_undelivered_deltas_count_mismatch_and_formal_result_wins(monkeypatch, ack):
    counter = _Counter()
    monkeypatch.setattr(model_call, "_STREAM_RESULT_MISMATCH", counter)
    handler, context, objects, _client, _usage, _reports = setup(
        [{"content": "one"}, {"content": " two"}, {"finish_reason": "stop"}], ack=ack
    )
    assert (await handler.execute(request("model.call"), context)).status == "succeeded"
    assert objects.written[0][1]["message"]["content"] == "one two"
    assert len(counter.added) == (0 if ack else 1)


def test_p3_progress_record_stream_fields_are_validated():
    base = {
        "run_id": "80000000-0000-0000-0000-000000000001",
        "activity_id": "70000000-0000-0000-0000-000000000001",
        "generation": 0,
        "claim_generation": 1,
        "sequence": 1,
        "progress": 0,
        "owner_user_id": "user-1",
        "team_id": None,
        "occurred_at": datetime.now(UTC),
    }
    record = ActivityProgressRecord(**base, kind="text_delta", seq=0, text="a")
    assert progress_payload(record)["seq"] == 0
    assert "seq" not in progress_payload(ActivityProgressRecord(**base, kind="step"))
    for bad in (
        {"kind": "text_delta", "seq": 0},
        {"kind": "text_delta", "text": "a"},
        {"kind": "step", "seq": 0, "text": "a"},
        {"kind": "text_delta", "seq": -1, "text": "a"},
        {"kind": "text_delta", "seq": 0, "text": "a" * 4097},
        {"kind": "unknown"},
    ):
        with pytest.raises(pydantic.ValidationError):
            ActivityProgressRecord(**base, **bad)
    tool = ActivityProgressRecord(**base, kind="tool_calls_started", message="write_file")
    assert progress_payload(tool)["kind"] == "tool_calls_started"


# --- provider error classification ----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("status", [500, 503])
async def test_provider_5xx_maps_to_provider_unavailable(provider, status):
    client = await stream_fixture(provider, status=status)
    handler, context, objects, _client, _usage, _reports = setup(client=client, family="agent")
    outcome = await handler.execute(request("model.call"), context)
    assert outcome.failure_code == "MODEL_PROVIDER_UNAVAILABLE"
    assert not objects.written


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", PROVIDERS)
async def test_provider_5xx_through_resilient_client_maps_after_attempts(provider):
    from tests.app.infrastructure.external.llm.test_resilient_llm import (
        ResilientLLMClient,
        _model,
        _policy,
    )

    native = await stream_fixture(provider, status=503)
    resilient = ResilientLLMClient(native, _model("m"), policy=_policy(fallback_enabled=False))
    handler, context, _objects, _client, _usage, _reports = setup(client=resilient, family="agent")
    outcome = await handler.execute(request("model.call"), context)
    assert outcome.failure_code == "MODEL_PROVIDER_UNAVAILABLE"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("status", [400, 401, 429])
async def test_provider_4xx_is_not_provider_unavailable(provider, status):
    client = await stream_fixture(provider, status=status)
    handler, context, _objects, _client, _usage, _reports = setup(client=client, family="agent")
    with pytest.raises(ServerRequestsError):
        await handler.execute(request("model.call"), context)


def _status_error(cls, status, body=None):
    response = httpx.Response(status, request=httpx.Request("POST", "https://x.test/v1"))
    return cls("provider error", response=response, body=body)


def _raised(build):
    try:
        build()
    except Exception as error:  # noqa: BLE001 - capture the chained exception
        return error
    raise AssertionError("expected an exception")


def _raise_from(error, cause):
    raise error from cause


def _raise_while_handling(first, second, *, suppress=False):
    try:
        raise first
    except type(first):
        if suppress:
            raise second from None
        raise second  # noqa: B904 - implicit context chaining is the subject under test


def test_provider_server_error_classification():
    from app.infrastructure.external.llm.resilient_llm import ModelUnavailableError

    server = _status_error(openai.InternalServerError, 503)
    assert _provider_server_error(server)
    wrapped = _raised(
        lambda: _raise_from(
            ModelUnavailableError("down"),
            _raised(lambda: _raise_from(ServerRequestsError("调用LLM失败"), server)),
        )
    )
    assert _provider_server_error(wrapped)
    upstream = httpx.Response(502, request=httpx.Request("POST", "https://x.test"))
    http_502 = httpx.HTTPStatusError("bad gateway", request=upstream.request, response=upstream)
    assert _provider_server_error(_raised(lambda: _raise_from(ServerRequestsError(), http_502)))

    negatives = [
        _status_error(openai.BadRequestError, 400),
        _status_error(openai.AuthenticationError, 401),
        _status_error(openai.BadRequestError, 400, body={"code": "content_policy_violation"}),
        RuntimeError("no status"),
        # Our own HTTP mapping (status_code=500) is not a provider answer.
        ServerRequestsError("Anthropic API error"),
        _raised(
            lambda: _raise_from(
                ServerRequestsError(), _status_error(openai.AuthenticationError, 401)
            )
        ),
        # A non-transient provider answer raised while handling a 5xx is decisive.
        _raised(lambda: _raise_while_handling(server, _status_error(openai.BadRequestError, 400))),
        # Explicitly suppressed context is not followed.
        _raised(lambda: _raise_while_handling(server, ValueError("bad"), suppress=True)),
    ]
    for error in negatives:
        assert not _provider_server_error(error), error


class ResilientInner(StreamClient):
    """StreamClient accepting the full adapter signature ResilientLLMClient passes."""

    def stream_invoke(self, messages, tools=None, *_args, **_kwargs):
        return super().stream_invoke(messages, tools)


def _adapter_wrapped(error):
    """What the real adapters raise: ServerRequestsError chained from the SDK error."""
    return _raised(lambda: _raise_from(ServerRequestsError("调用LLM失败"), error))


def _timeout_errors():
    request_ = httpx.Request("POST", "https://x.test/v1")
    return [
        openai.APITimeoutError(request=request_),
        httpx.ReadTimeout("read timed out", request=request_),
        TimeoutError(),
    ]


@pytest.mark.asyncio
async def test_circuit_open_without_provider_status_maps_to_provider_unavailable():
    from unittest.mock import AsyncMock

    from tests.app.infrastructure.external.llm.test_resilient_llm import (
        ResilientLLMClient,
        _model,
        _policy,
    )

    resilient = ResilientLLMClient(
        ResilientInner([{"content": "never"}]), _model("m"), policy=_policy(fallback_enabled=False)
    )
    resilient._breaker.allow_request = AsyncMock(return_value="deny")
    handler, context, objects, _client, _usage, reports = setup(client=resilient, family="agent")
    outcome = await handler.execute(request("model.call"), context)
    assert outcome.failure_code == "MODEL_PROVIDER_UNAVAILABLE"
    assert not objects.written
    assert not reports


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _timeout_errors(), ids=["openai", "httpx", "builtin"])
async def test_sdk_and_transport_timeouts_map_to_model_call_timeout(error):
    handler, context, objects, _client, _usage, _reports = setup([error])
    outcome = await handler.execute(request("model.call"), context)
    assert outcome.failure_code == "MODEL_CALL_TIMEOUT"
    assert not objects.written


class PoolTimeoutConfigError(RuntimeError):
    pass


# Shaped like sqlalchemy.exc.TimeoutError (DB pool), not a builtin TimeoutError.
DbPoolTimeoutError = type("TimeoutError", (Exception,), {"__module__": "sqlalchemy.exc"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [PoolTimeoutConfigError("pool"), DbPoolTimeoutError("QueuePool limit reached")],
    ids=["name_contains_timeout", "db_pool_timeout"],
)
async def test_non_transport_timeout_lookalikes_are_not_model_call_timeout(error):
    handler, context, _objects, _client, _usage, _reports = setup([error])
    with pytest.raises(type(error)):
        await handler.execute(request("model.call"), context)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _timeout_errors(), ids=["openai", "httpx", "builtin"])
async def test_timeout_through_resilient_client_maps_to_model_call_timeout(error):
    from tests.app.infrastructure.external.llm.test_resilient_llm import (
        ResilientLLMClient,
        _model,
        _policy,
    )

    resilient = ResilientLLMClient(
        ResilientInner([_adapter_wrapped(error)]),
        _model("m"),
        policy=_policy(fallback_enabled=False),
    )
    handler, context, _objects, _client, _usage, _reports = setup(client=resilient, family="agent")
    outcome = await handler.execute(request("model.call"), context)
    assert outcome.failure_code == "MODEL_CALL_TIMEOUT"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        _status_error(openai.BadRequestError, 400),
        _status_error(openai.AuthenticationError, 401),
        _status_error(openai.BadRequestError, 400, body={"code": "content_policy_violation"}),
    ],
    ids=["4xx", "auth", "content_policy"],
)
async def test_client_errors_stay_non_retryable_through_resilient_client(error):
    from app.infrastructure.external.llm.resilient_llm import ModelUnavailableError
    from tests.app.infrastructure.external.llm.test_resilient_llm import (
        ResilientLLMClient,
        _model,
        _policy,
    )

    resilient = ResilientLLMClient(
        ResilientInner([_adapter_wrapped(error)]),
        _model("m"),
        policy=_policy(fallback_enabled=False),
    )
    handler, context, _objects, _client, _usage, _reports = setup(client=resilient, family="agent")
    with pytest.raises(ModelUnavailableError):
        await handler.execute(request("model.call"), context)


@pytest.mark.asyncio
async def test_replay_never_takes_the_streaming_path():
    class Replay:
        mismatch = None

    class Runtime:
        async def transport(self, context, *, request):
            return Replay()

    handler, context, _objects, client, _usage, reports = setup(
        [{"content": "streamed"}, {"finish_reason": "stop"}], family="agent"
    )
    handler._replay_runtime = Runtime()
    assert (await handler.execute(request("model.call"), context)).status == "succeeded"
    assert client.invoked == 1
    assert client.stream_closed == 0
    assert not [r for r in reports if r.kind == "text_delta"]


# --- unchanged stream guarantees ------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_exhausts_usage_preserves_output_and_reports_deltas():
    handler, context, objects, client, usage, reports = setup(
        [
            {"content": "private one", "reasoning_content": "secret"},
            {},
            {"content": " and two"},
            {"finish_reason": "stop"},
            {"usage": {"prompt_tokens": 11, "completion_tokens": 7}},
        ],
        ack=False,
    )
    result = await handler.execute(request("model.call"), context)
    assert result.status == "succeeded"  # display failure is not domain failure
    assert objects.written[0][1]["message"]["content"] == "private one and two"
    assert [(r.kind, r.seq, r.text) for r in reports] == [
        ("text_delta", 0, "private one"),
        ("text_delta", 1, " and two"),
        ("step", None, None),
    ]
    assert reports[-1].message == "Model response complete"
    assert [r.progress for r in reports] == [0, 0, 100]
    assert usage.records[0]["completion_tokens"] == 7
    assert len(client.contexts) == 5
    assert all(model is not None for _, model in client.contexts)
    assert client.closed == client.stream_closed == 1
    assert client.invoked == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks",
    [
        [{"content": "partial"}],
        [{"content": "partial"}, RuntimeError("transport")],
        [{"content": "partial"}, asyncio.CancelledError()],
        [{"tool_calls": [{"function": {"arguments": "private"}}]}],
        [{"finish_reason": "stop"}, {"content": "late"}],
    ],
)
async def test_incomplete_stream_never_writes_success_and_closes(chunks):
    handler, context, objects, client, usage, reports = setup(chunks)
    with pytest.raises((ValueError, RuntimeError, asyncio.CancelledError)):
        await handler.execute(request("model.call"), context)
    assert not objects.written
    assert not usage.records
    assert all(r.progress != 100 for r in reports)
    assert all("private" not in (r.text or "") + r.message for r in reports)
    assert client.closed == client.stream_closed == 1
    assert client.invoked == 0


@pytest.mark.asyncio
async def test_missing_usage_stays_missing_after_complete_stream():
    handler, context, _objects, _client, usage, _reports = setup(
        [{"content": "ok"}, {"finish_reason": "stop"}]
    )
    assert (await handler.execute(request("model.call"), context)).status == "succeeded"
    assert not usage.records


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "source", "family", "tools", "streams"),
    [
        (False, "session", "ask", False, False),
        (True, "evaluation_isolated_case", "ask", False, False),
        (True, "session", "agent", False, True),
        (True, "session", "ask", True, True),
    ],
)
async def test_stream_switch_and_evaluation_paths(enabled, source, family, tools, streams):
    chunks = [{"content": "ok"}, {"finish_reason": "stop"}]
    handler, context, _objects, client, _usage, _reports = setup(
        chunks, enabled=enabled, source=source, family=family
    )
    assert (
        await handler.execute(request("model.call", input_payload={"allow_tools": tools}), context)
    ).status == "succeeded"
    assert client.closed == 1
    assert client.invoked == int(not streams)
    assert client.stream_closed == int(streams)
    if streams:
        assert (client.tools[0] is not None) == tools


@pytest.mark.asyncio
async def test_owned_client_closes_on_message_setup_failure():
    handler, context, objects, client, _, _ = setup([])
    objects.input["conversation"] = "invalid"
    with pytest.raises(TypeError):
        await handler.execute(request("model.call"), context)
    assert client.closed == 1


@pytest.mark.asyncio
async def test_close_error_does_not_replace_cancel_and_quota_rejection_closes():
    from app.domain.errors import TooManyRequestsError

    handler, context, _objects, client, _, _ = setup([asyncio.CancelledError()])

    async def close_error():
        client.closed += 1
        raise RuntimeError("close")

    client.aclose = close_error
    with pytest.raises(asyncio.CancelledError):
        await handler.execute(request("model.call"), context)
    assert client.closed == 1
    handler, context, _objects, client, _, _ = setup([])

    class Quota:
        async def check_model_call_budget(self, **kwargs):
            raise TooManyRequestsError("quota")

    handler._quota = Quota()
    assert (
        await handler.execute(request("model.call"), context)
    ).failure_code == "MODEL_CALL_BUDGET_EXCEEDED"
    assert client.closed == 1
    assert not client.invoked


@pytest.mark.asyncio
@pytest.mark.usefixtures("postgres_integration")
async def test_p3_text_delta_lands_only_on_public_progress_feed_sanitized():
    from uuid import UUID, uuid4

    from sqlalchemy import func, select

    from app.domain.models.authorization import AuthorizationContext
    from app.domain.models.scope import OwnerScope
    from app.infrastructure.execution.models import ExecutionEventORM, ExecutionPublicEventORM
    from app.infrastructure.execution.postgres_formal_projector import PostgresFormalProjector
    from app.infrastructure.execution.postgres_progress_sink import PostgresActivityProgressSink
    from app.infrastructure.models.execution_view import ExecutionViewObservationORM
    from tests.app.execution_test_support import execution_admin_session
    from tests.app.infrastructure.execution.test_snapshot_store import seed_stream

    stream, _ = await seed_stream(execution_admin_session)
    run_id = UUID(stream.stream_id)

    async def formal_events(session):
        return await session.scalar(
            select(func.count())
            .select_from(ExecutionEventORM)
            .where(ExecutionEventORM.stream_id == stream.stream_id)
        )

    try:
        async with execution_admin_session() as session:
            before = await formal_events(session)
        sink = PostgresActivityProgressSink(
            session_factory=execution_admin_session,
            authorization=AuthorizationContext.system("p3-text-delta"),
        )
        base = {
            "run_id": run_id,
            "activity_id": uuid4(),
            "generation": 0,
            "claim_generation": 1,
            "progress": 0,
            "owner_user_id": "snapshot-user",
            "team_id": None,
            "occurred_at": datetime.now(UTC),
        }
        records = [
            ActivityProgressRecord(
                **base, sequence=1, kind="text_delta", phase="model_response", seq=0, text="你好"
            ),
            ActivityProgressRecord(
                **base,
                sequence=2,
                kind="text_delta",
                phase="model_response",
                seq=1,
                text=" sk-ABCDEF0123456789 password=hidden",
            ),
            ActivityProgressRecord(
                **base, sequence=3, kind="tool_calls_started", message="write_file"
            ),
        ]
        for record in records:
            assert await sink.record(record)
        assert await sink.record(records[1])  # redelivery deduplicates
        async with execution_admin_session() as session:
            rows = (
                await session.scalars(
                    select(ExecutionPublicEventORM)
                    .where(ExecutionPublicEventORM.run_id == run_id)
                    .order_by(ExecutionPublicEventORM.seq)
                )
            ).all()
            payloads = [row.payload for row in rows]
            assert [(p["kind"], p.get("seq")) for p in payloads] == [
                ("text_delta", 0),
                ("text_delta", 1),
                ("tool_calls_started", None),
            ]
            public = json.dumps(payloads, ensure_ascii=False)
            assert payloads[0]["text"] == "你好"
            assert "sk-ABCDEF" not in public
            assert "hidden" not in public
            observations = (
                await session.scalars(
                    select(ExecutionViewObservationORM).where(
                        ExecutionViewObservationORM.run_id == run_id,
                        ExecutionViewObservationORM.source_kind == "progress",
                    )
                )
            ).all()
            assert len(observations) == 3
            assert "你好" not in json.dumps(
                [o.public_payload for o in observations], ensure_ascii=False
            )
            assert await formal_events(session) == before
    finally:
        projector = PostgresFormalProjector(
            session_factory=execution_admin_session,
            authorization=AuthorizationContext.system("p3-text-delta-drain"),
        )
        while (
            await projector.run_once(OwnerScope.personal("snapshot-user"), limit=1000)
        ).processed:
            pass


@pytest.mark.asyncio
async def test_message_order_error_reports_its_code_without_charging_the_candidate():
    from app.infrastructure.external.llm.anthropic_wire import AnthropicMessageOrderError
    from tests.app.infrastructure.external.llm.test_resilient_llm import (
        ResilientLLMClient,
        _model,
        _policy,
    )

    resilient = ResilientLLMClient(
        ResilientInner([AnthropicMessageOrderError("first message must be user")]),
        _model("m"),
        policy=_policy(max_attempts_per_call=3),
    )
    handler, context, objects, _client, _usage, _reports = setup(client=resilient, family="agent")
    outcome = await handler.execute(request("model.call"), context)
    assert outcome.failure_code == "MODEL_MESSAGE_ORDER_INVALID"
    assert not objects.written
    resilient._breaker.record_failure.assert_not_awaited()
