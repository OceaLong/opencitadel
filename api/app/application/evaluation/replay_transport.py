"""replay_full transport: serve cassette outcomes in place of the provider network send.

The concrete adapter still builds the provider-native payload and the dispatch
guard still runs ``before_send``; only the send itself is replaced. Matching is
by (next ordinal within the logical identity, native payload digest). Any
divergence fails closed with ``ReplayMismatch``; nothing ever reaches a provider.
"""

import json
from collections.abc import Awaitable, Callable, Mapping

import httpx

from app.domain.evaluation.cassette import (
    CassetteEntry,
    CassetteRejection,
    CassetteResponse,
    ModelCassette,
)
from app.domain.evaluation.errors import ReplayMismatch
from app.domain.evaluation.payload_diff import first_divergent_field
from app.domain.execution.context_models import context_digest

_REPLAY_ID = "replay"


class ReplayedRejection(httpx.HTTPStatusError, RuntimeError):
    """A recorded conclusive rejection, raised like the provider's own status error.

    ``RuntimeError`` keeps it inside the adapters' and ``ResilientLLMClient``'s
    error handling so retry/fallback runs exactly as it did when recorded.
    """

    def __init__(self, rejection: CassetteRejection, provider: str):
        request = httpx.Request("POST", f"https://replay.invalid/{provider}")
        body = {"error": {"code": rejection.code, "type": rejection.code}}
        response = httpx.Response(rejection.status, json=body, request=request)
        super().__init__(
            f"Error code: {rejection.status} - replayed provider rejection {rejection.code}",
            request=request,
            response=response,
        )
        self.rejection = {"status": rejection.status, "code": rejection.code}


def _compact(value: dict) -> dict:
    return {key: item for key, item in value.items() if item is not None}


def _native_usage(usage: dict | None, provider: str) -> dict | None:
    """Rebuild provider-native token fields from the normalized settlement usage."""
    if not isinstance(usage, dict):
        return None
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if provider == "anthropic":
        states = usage.get("category_states") or {}
        native = _compact(
            {
                "input_tokens": usage.get("uncached_tokens"),
                "output_tokens": completion,
                "cache_read_input_tokens": usage.get("cache_read_tokens")
                if states.get("cached_tokens") == "reported"
                else None,
                "cache_creation_input_tokens": usage.get("cache_write_tokens")
                if states.get("cache_write_tokens") == "reported"
                else None,
            }
        )
    elif provider == "gemini":
        reasoning = usage.get("reasoning_tokens")
        visible = usage.get("visible_output_tokens")
        if visible is None and completion is not None:
            visible = completion - (reasoning or 0)
        native = _compact(
            {
                "promptTokenCount": prompt,
                "candidatesTokenCount": visible,
                "thoughtsTokenCount": reasoning,
                "cachedContentTokenCount": usage.get("cached_tokens"),
                "totalTokenCount": usage.get("native_total_tokens") or usage.get("total_tokens"),
            }
        )
    else:
        if prompt is None or completion is None:
            return None
        native = {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": usage.get("native_total_tokens") or prompt + completion,
        }
        if usage.get("cached_tokens") is not None:
            native["prompt_tokens_details"] = {"cached_tokens": usage["cached_tokens"]}
        if usage.get("reasoning_tokens") is not None:
            native["completion_tokens_details"] = {"reasoning_tokens": usage["reasoning_tokens"]}
    return native or None


def _openai_calls(calls) -> list[dict]:
    result = []
    for index, call in enumerate(calls):
        function = call.get("function") or {}
        arguments = function.get("arguments", call.get("arguments", call.get("input")))
        result.append(
            {
                "id": call.get("id") or f"call_{index}",
                "type": "function",
                "function": {
                    "name": function.get("name") or call.get("name"),
                    "arguments": arguments
                    if isinstance(arguments, str)
                    else json.dumps(arguments or {}),
                },
            }
        )
    return result


def _anthropic_calls(calls) -> list[dict]:
    result = []
    for index, call in enumerate(calls):
        function = call.get("function") or {}
        arguments = call.get("input", function.get("arguments"))
        if isinstance(arguments, str):
            arguments = json.loads(arguments) if arguments else {}
        result.append(
            {
                "type": "tool_use",
                "id": call.get("id") or f"toolu_{index}",
                "name": call.get("name") or function.get("name"),
                "input": arguments or {},
            }
        )
    return result


def _gemini_calls(calls) -> list[dict]:
    result = []
    for call in calls:
        function = call.get("function") or {}
        arguments = call.get("args", function.get("arguments", call.get("input")))
        if isinstance(arguments, str):
            arguments = json.loads(arguments) if arguments else {}
        result.append(
            {"functionCall": {"name": call.get("name") or function.get("name"), "args": arguments}}
        )
    return result


def native_response(response: CassetteResponse, provider: str, model: str) -> dict:
    """Provider-native response body equivalent to the recorded outcome."""
    model = response.response_model or model
    usage = _native_usage(response.usage, provider)
    if provider == "anthropic":
        content = [{"type": "text", "text": response.content}] if response.content else []
        body = {
            "id": _REPLAY_ID,
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [*content, *_anthropic_calls(response.tool_calls)],
            "stop_reason": response.finish_reason,
        }
        return _compact({**body, "usage": usage})
    if provider == "gemini":
        parts = [{"text": response.content}] if response.content else []
        candidate = _compact(
            {
                "index": 0,
                "content": {
                    "role": "model",
                    "parts": [*parts, *_gemini_calls(response.tool_calls)],
                },
                "finishReason": response.finish_reason,
            }
        )
        return _compact({"candidates": [candidate], "usageMetadata": usage, "modelVersion": model})
    message = _compact(
        {
            "role": "assistant",
            "content": response.content,
            "tool_calls": _openai_calls(response.tool_calls) or None,
        }
    )
    if "content" not in message:
        message["content"] = None
    body = {
        "id": _REPLAY_ID,
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": response.finish_reason}],
    }
    return _compact({**body, "usage": usage})


def _openai_chunks(response: CassetteResponse, model: str, usage: dict | None) -> list[dict]:
    def chunk(choices, **extra):
        return {
            "id": _REPLAY_ID,
            "object": "chat.completion.chunk",
            "created": 0,
            "model": model,
            "choices": choices,
            **extra,
        }

    chunks = [
        chunk([{"index": 0, "delta": _compact({"role": "assistant", "content": response.content})}])
    ]
    calls = [{"index": i, **call} for i, call in enumerate(_openai_calls(response.tool_calls))]
    delta = {"tool_calls": calls} if calls else {}
    chunks.append(
        chunk([{"index": 0, "delta": delta, "finish_reason": response.finish_reason or "stop"}])
    )
    if usage is not None:
        chunks.append(chunk([], usage=usage))
    return chunks


def _anthropic_chunks(response: CassetteResponse, model: str, usage: dict | None) -> list[dict]:
    usage = usage or {}
    output = {"output_tokens": usage["output_tokens"]} if "output_tokens" in usage else {}
    start_usage = {key: value for key, value in usage.items() if key != "output_tokens"}
    events = [
        {
            "type": "message_start",
            "message": {
                "id": _REPLAY_ID,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "usage": start_usage,
            },
        }
    ]
    blocks = [{"type": "text", "text": response.content}] if response.content else []
    blocks += _anthropic_calls(response.tool_calls)
    for index, block in enumerate(blocks):
        if block["type"] == "text":
            start = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
        else:
            start = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        events += [
            {"type": "content_block_start", "index": index, "content_block": start},
            {"type": "content_block_delta", "index": index, "delta": delta},
            {"type": "content_block_stop", "index": index},
        ]
    events += [
        {
            "type": "message_delta",
            "delta": {"stop_reason": response.finish_reason or "end_turn"},
            "usage": output,
        },
        {"type": "message_stop"},
    ]
    return events


class ReplayTransport:
    """Serves one complete cassette, in ordinal order, without any provider send."""

    def __init__(
        self,
        cassette: ModelCassette,
        *,
        on_consume: Callable[[CassetteEntry], Awaitable[None]] | None = None,
        logical_identity: str | None = None,
        attempt: int | None = None,
        requests: Mapping[str, dict] | None = None,
        case_key: str | None = None,
        repetition: int | None = None,
    ):
        # Preflight blocks incomplete cassettes already; the transport fails closed too.
        if not cassette.complete:
            raise ReplayMismatch("cassette_incomplete")
        # A multi-case cassette holds one chain per dataset case: this Run replays
        # only its own case's chain; an unknown case never falls back to another.
        chain = cassette.chain(case_key, repetition)
        if not chain:
            raise ReplayMismatch("cassette_case_unknown")
        # One Activity attempt replays only the sends recorded for that same
        # (logical identity, attempt), in fallback order.
        self._entries = sorted(
            (
                entry
                for entry in chain
                if (logical_identity is None or entry.logical_identity == logical_identity)
                and (attempt is None or entry.attempt == attempt)
            ),
            key=lambda entry: (entry.attempt, entry.fallback_ordinal, entry.ordinal),
        )
        self._on_consume = on_consume
        # Which call this transport serves (diagnostics; recording tools read it).
        self.logical_identity, self.attempt = logical_identity, attempt
        # Redacted recorded request bodies by native payload digest: diagnostics only.
        self.requests = dict(requests or {})
        self.consumed = 0
        self.last: CassetteEntry | None = None
        self.mismatch: ReplayMismatch | None = None

    @property
    def real_sends(self) -> int:
        """Provider sends performed by this transport: none, by construction."""
        return 0

    def _diverged(self, reason, expected, actual, field):
        self.mismatch = ReplayMismatch(
            reason,
            detail={"expected": expected, "actual": actual, "first_divergent_field": field},
        )
        raise self.mismatch

    def expects(self, payload: dict) -> bool:
        """Whether ``payload`` is exactly the next recorded send (nothing consumed).

        Adapters use it to send the request shape that was actually recorded
        where a live process chose it from state the replay process lacks
        (e.g. a learned thinking-shape fallback).
        """
        if self.mismatch is not None or self.consumed >= len(self._entries):
            return False
        return context_digest(payload) == self._entries[self.consumed].native_payload_digest

    async def replay(self, payload: dict, *, provider: str) -> dict:
        if self.mismatch is not None:
            raise self.mismatch
        actual = context_digest(payload)
        if self.consumed >= len(self._entries):
            self._diverged("cassette_exhausted", None, actual, None)
        entry = self._entries[self.consumed]
        if actual != entry.native_payload_digest:
            from app.application.services.execution_usage_service import request_snapshot

            recorded = self.requests.get(entry.native_payload_digest)
            field = (
                first_divergent_field(recorded, request_snapshot(payload)["request"])
                if isinstance(recorded, dict)
                else None
            )
            self._diverged("cassette_payload_mismatch", entry.native_payload_digest, actual, field)
        self.consumed += 1
        self.last = entry
        if self._on_consume is not None:
            await self._on_consume(entry)
        if entry.rejection is not None:
            raise ReplayedRejection(entry.rejection, provider)
        return native_response(entry.response, provider, entry.request_model)

    def chunks(self, provider: str) -> list[dict]:
        """The last replayed response as the minimal native stream the adapters accept."""
        entry = self.last
        response = entry.response
        model = response.response_model or entry.request_model
        usage = _native_usage(response.usage, provider)
        if provider == "anthropic":
            return _anthropic_chunks(response, model, usage)
        if provider == "gemini":
            return [native_response(response, provider, entry.request_model)]
        return _openai_chunks(response, model, usage)

    def settlement(self) -> tuple[dict | None, str | None, dict]:
        """(normalized usage, response model, redacted response object) of the last entry."""
        response = self.last.response
        body = {
            "content": response.content,
            "tool_calls": list(response.tool_calls),
            "finish_reason": response.finish_reason,
            "model": response.response_model,
        }
        if response.reasoning_ref is not None:
            body["reasoning_ref"] = response.reasoning_ref
        return response.usage, response.response_model, body


__all__ = ["ReplayTransport", "ReplayedRejection", "native_response"]
