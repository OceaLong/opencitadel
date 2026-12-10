"""Exactly one guard permit per adapter transport send, including fallbacks."""

import json
import logging
from contextlib import asynccontextmanager, suppress
from time import monotonic
from urllib.parse import urlsplit

import httpx
from openai import APIStatusError

from app.application.ports.inference_dispatch import (
    current_dispatch,
    current_replay_transport,
    require_active_activity_lease,
)
from app.infrastructure.external.llm.base_llm import normalize_usage
from app.infrastructure.external.llm.response_capture import (
    ResponseAssembler,
    bounded,
    redacted_response,
    rejection_shape,
)

_logger = logging.getLogger(__name__)


def _redacted_response(data, provider):
    return bounded(redacted_response(data, provider))


def _captured_response(data, provider):
    """Best-effort cassette object; a capture defect never fails the send."""
    try:
        return _redacted_response(data, provider)
    except Exception:  # noqa: BLE001 - capture is derived evidence only
        _logger.warning("response capture failed")
        return None


async def _physical_identity(guard, model, payload):
    require_active_activity_lease()
    if guard is None:
        return None
    permit = await guard.before_send(model, payload)
    # Budget/storage admission may suspend longer than the confirmed Activity
    # lease. Recheck immediately before consuming the permit and network send.
    require_active_activity_lease()
    # New durable guards expose a one-use permit only after commit. Existing
    # F07-only guards remain compatible during the explicit composition rollout.
    return permit.consume() if hasattr(permit, "consume") else permit


# Conclusive native rejections release only physical occupancy. They are not
# statements of zero billing. Timeouts/conflicts/server errors remain unknown.
_NATIVE_REJECTIONS = {
    "openai": ("api.openai.com", {400, 401, 403, 404, 422, 429}),
    "anthropic": ("api.anthropic.com", {400, 401, 403, 404, 413, 429}),
    "gemini": ("generativelanguage.googleapis.com", {400, 403, 404, 429}),
}


def _native_rejection(response, model, provider):
    native = _NATIVE_REJECTIONS.get(provider)
    if native is None or model is None or model.provider.value != provider:
        return False
    if not isinstance(response, httpx.Response) or response.status_code not in native[1]:
        return False
    try:
        actual = urlsplit(str(response.request.url))
    except RuntimeError:
        # A response without its originating request cannot establish a
        # conclusive native rejection; keep the dispatch outcome unknown.
        return False
    configured = urlsplit(model.base_url)
    if any(
        url.scheme != "https"
        or url.hostname != native[0]
        or url.port not in (None, 443)
        or url.username
        or url.password
        for url in (configured, actual)
    ):
        return False
    if provider == "openai":
        return configured.path.rstrip("/") in ("", "/v1") and actual.path == "/v1/chat/completions"
    if provider == "anthropic":
        return configured.path.rstrip("/") == "" and actual.path == "/v1/messages"
    return (
        configured.path.rstrip("/") == ""
        and actual.path.startswith("/v1beta/models/")
        and actual.path.endswith((":generateContent", ":streamGenerateContent"))
    )


async def _rejection_completion(guard, identity, model, provider, response):
    if (
        guard is not None
        and hasattr(guard, "after_completion")
        and _native_rejection(response, model, provider)
    ):
        try:
            rejection = rejection_shape(response)
        except Exception:  # noqa: BLE001 - keep the conclusive status evidence
            rejection = {"status": response.status_code, "code": f"http_{response.status_code}"}
        await guard.after_completion(identity, None, rejection=rejection)


def _elapsed_ms(start, end):
    return max(0, int((end - start) * 1000))


def with_latency(usage, started, first_token, finished):
    """Attach provider response-time evidence (milliseconds, never text)."""
    total = _elapsed_ms(started, finished)
    if first_token is None:
        ttft, stream = None, None
    else:
        ttft = _elapsed_ms(started, first_token)
        stream = _elapsed_ms(first_token, finished)
    return {**usage, "latency": {"ttft_ms": ttft, "stream_ms": stream, "total_ms": total}}


async def _replayed_rejection(guard, identity, error):
    rejection = getattr(error, "rejection", None)
    if guard is not None and rejection is not None and hasattr(guard, "after_completion"):
        await guard.after_completion(identity, None, rejection=rejection)


def _replay_settlement(guard, identity, transport, provider, started):
    """Settle a replayed send once, with cassette usage; replay has no first-token time."""
    usage, revision, body = transport.settlement()
    done = False

    async def settle():
        nonlocal done
        if done or guard is None:
            return
        done = True
        base = usage if usage is not None else normalize_usage(None, provider=provider)
        await guard.after_send(
            identity, with_latency(base, started, None, monotonic()), revision, response=body
        )

    return settle


async def _replayed_send(transport, guard, identity, payload, provider):
    """Network send replaced by the cassette; before_send has already run."""
    from openai.types.chat import ChatCompletion, ChatCompletionChunk

    started = monotonic()
    try:
        data = await transport.replay(payload, provider=provider)
    except httpx.HTTPStatusError as error:
        await _replayed_rejection(guard, identity, error)
        if provider == "openai":
            raise  # the SDK raises status errors; HTTP adapters read the response
        return error.response
    settle = _replay_settlement(guard, identity, transport, provider, started)
    if payload.get("stream"):
        chunks = transport.chunks(provider)
        if provider == "openai":
            chunks = [ChatCompletionChunk.model_validate(chunk) for chunk in chunks]
        return ReplayedStream(chunks, settle)
    await settle()
    if provider == "openai":
        return ChatCompletion.model_validate(data)
    request = httpx.Request("POST", f"https://replay.invalid/{provider}")
    return httpx.Response(200, json=data, request=request)


async def physical_send(send, payload, *, provider):
    guard, model = current_dispatch.get()
    identity = await _physical_identity(guard, model, payload)
    transport = current_replay_transport.get()
    if transport is not None:
        return await _replayed_send(transport, guard, identity, payload, provider)
    started = monotonic()
    # Allocation is committed first. Any exception/cancellation/process death
    # leaves the durable intent unknown; no finally block is needed to invent it.
    try:
        response = await send()
        finished = monotonic()
    except APIStatusError as exc:
        await _rejection_completion(guard, identity, model, provider, exc.response)
        raise
    if isinstance(response, httpx.Response) and not response.is_success:
        await _rejection_completion(guard, identity, model, provider, response)
        return response
    if guard is not None:
        if hasattr(response, "__aiter__"):
            return SDKStream(
                response, StreamEvidence(guard, identity, provider, payload, started=started)
            )
        if isinstance(response, dict):
            data = response
        elif hasattr(response, "model_dump"):
            data = response.model_dump()
        elif hasattr(response, "json"):
            try:
                data = response.json()
            except (ValueError, TypeError):
                data = {}
        else:
            # Streaming send: intent stays unknown unless stream accounting
            # is explicitly settled by its caller. Do not pretend free usage.
            data = {}
        raw = data.get("usageMetadata") if provider == "gemini" else data.get("usage")
        # Non-streaming: the first token arrives with the whole response.
        usage = with_latency(normalize_usage(raw, provider=provider), started, finished, finished)
        revision = data.get("modelVersion") if provider == "gemini" else data.get("model")
        await guard.after_send(
            identity,
            usage,
            revision if isinstance(revision, str) else None,
            response=_captured_response(data, provider),
        )
    return response


class StreamEvidence:
    def __init__(self, guard, identity, provider, payload=None, *, started=None):
        payload = payload or {}
        self.started = monotonic() if started is None else started
        self.first_token = None
        requested = (
            payload.get("generationConfig", {}).get("candidateCount", 1)
            if provider == "gemini"
            else payload.get("n", 1)
        )
        self.expected_choices = requested if type(requested) is int and requested > 0 else None
        self.finished_choices = set()
        self.guard, self.identity, self.provider = guard, identity, provider
        self.raw, self.revision = {}, None
        self.assembler = ResponseAssembler(provider)
        self.terminal = self.final_usage = self.failed = self.recorded = False

    def observe(self, data):
        if self.first_token is None:
            self.first_token = monotonic()
        if not isinstance(data, dict):
            return
        self.assembler.observe(data)
        self._observe_evidence(data)

    def _observe_evidence(self, data):
        if data.get("error") or data.get("type") == "error":
            self.failed = True
        if self.provider == "anthropic":
            self.terminal |= data.get("type") == "message_stop"
            self.final_usage |= (
                data.get("type") == "message_delta"
                and type((data.get("usage") or {}).get("output_tokens")) is int
            )
        elif self.provider == "gemini":
            self._observe_choices(data.get("candidates", []), "finishReason")
            self.final_usage |= self.terminal and isinstance(data.get("usageMetadata"), dict)
        else:
            self._observe_choices(data.get("choices", []), "finish_reason")
            self.final_usage |= (
                self.terminal and data.get("choices") == [] and isinstance(data.get("usage"), dict)
            )
        if self.provider == "anthropic" and isinstance(data.get("message"), dict):
            self._observe_evidence(data["message"])
        raw = data.get("usageMetadata") if self.provider == "gemini" else data.get("usage")
        if isinstance(raw, dict):
            self.raw.update(raw)
        revision = data.get("modelVersion") if self.provider == "gemini" else data.get("model")
        if isinstance(revision, str):
            self.revision = revision

    def _observe_choices(self, choices, finish_key):
        if self.expected_choices is None:
            return
        for choice in choices:
            if not isinstance(choice, dict) or not choice.get(finish_key):
                continue
            index = choice.get("index", 0 if self.expected_choices == 1 else None)
            if type(index) is int and 0 <= index < self.expected_choices:
                self.finished_choices.add(index)
        self.terminal = len(self.finished_choices) == self.expected_choices

    async def finish(self):
        if self.recorded or self.guard is None or not self.terminal or self.failed:
            return
        if self.final_usage:
            usage = with_latency(
                normalize_usage(self.raw, provider=self.provider),
                self.started,
                self.first_token,
                monotonic(),
            )
            await self.guard.after_send(
                self.identity, usage, self.revision, response=self.assembler.result()
            )
        elif hasattr(self.guard, "after_completion"):
            await self.guard.after_completion(
                self.identity, self.revision, response=self.assembler.result()
            )
        self.recorded = True


class SDKStream:
    def __init__(self, stream, evidence):
        self.stream, self.evidence = stream, evidence

    def __getattr__(self, key):
        return getattr(self.stream, key)

    async def __aiter__(self):
        async for chunk in self.stream:
            self.evidence.observe(chunk.model_dump() if hasattr(chunk, "model_dump") else chunk)
            yield chunk
        await self.evidence.finish()


class HTTPStream:
    def __init__(self, response, evidence):
        self.response, self.evidence = response, evidence

    def __getattr__(self, key):
        return getattr(self.response, key)

    async def aiter_lines(self):
        async for line in self.response.aiter_lines():
            if line.startswith("data:"):
                with suppress(ValueError, TypeError):
                    self.evidence.observe(json.loads(line[5:].strip()))
            yield line
        await self.evidence.finish()


class ReplayedStream:
    """A cassette outcome as a stream: SDK chunks (OpenAI) or SSE lines (HTTP adapters)."""

    status_code = 200
    is_success = True

    def __init__(self, chunks, settle):
        self._chunks, self._settle = chunks, settle

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk
        await self._settle()

    async def aiter_lines(self):
        for chunk in self._chunks:
            yield "data: " + json.dumps(chunk, ensure_ascii=False)
            yield ""
        await self._settle()

    async def aread(self):
        return b""

    async def close(self):
        return None


@asynccontextmanager
async def physical_stream(client, url, *, payload, provider, headers=None):
    guard, model = current_dispatch.get()
    identity = await _physical_identity(guard, model, payload)
    transport = current_replay_transport.get()
    if transport is not None:
        started = monotonic()
        try:
            await transport.replay(payload, provider=provider)
        except httpx.HTTPStatusError as error:
            await _replayed_rejection(guard, identity, error)
            yield error.response
            return
        yield ReplayedStream(
            transport.chunks(provider),
            _replay_settlement(guard, identity, transport, provider, started),
        )
        return
    started = monotonic()
    kwargs = {"json": payload}
    if headers is not None:
        kwargs["headers"] = headers
    async with client.stream("POST", url, **kwargs) as response:
        if not response.is_success:
            await _rejection_completion(guard, identity, model, provider, response)
            yield response
            return
        yield (
            HTTPStream(
                response, StreamEvidence(guard, identity, provider, payload, started=started)
            )
            if guard is not None
            else response
        )
