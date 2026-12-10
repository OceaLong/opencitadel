import json
import logging
from collections.abc import AsyncGenerator
from typing import Any

import httpx
from opentelemetry import metrics

from app.application.ports.crypto import OutboundNetworkPolicy
from app.application.ports.inference_dispatch import current_replay_transport
from app.domain.errors import ServerRequestsError
from app.domain.external.llm import LLM
from app.domain.models.inference import InferenceCapabilities, ResolvedInferenceModel
from app.domain.models.thinking_compat import ThinkingPlan, plan_thinking, thinking_support
from app.infrastructure.external.llm.anthropic_wire import convert_messages, convert_tools
from app.infrastructure.external.llm.base_llm import (
    normalize_usage,
    openai_content_to_anthropic_parts,
)
from app.infrastructure.external.llm.dispatch import physical_send, physical_stream
from app.infrastructure.security.outbound_http import (
    DEFAULT_OUTBOUND_NETWORK_POLICY,
    create_ssrf_safe_async_client,
)

logger = logging.getLogger(__name__)

_SYNTHETIC_RESULT_TOOL = "emit_result"
_FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "refusal": "content_filter",
}


def _finish_reason(stop_reason: str, has_tool_calls: bool) -> str:
    """Anthropic stop reasons in the OpenAI vocabulary the stream contract uses."""
    if stop_reason == "tool_use" and not has_tool_calls:
        return "stop"  # synthetic structured-output tool: its JSON is the text
    return _FINISH_REASONS.get(stop_reason, stop_reason)


def _reasoning_block(block: dict[str, Any]) -> dict[str, Any] | None:
    """A response thinking block, tagged and copied verbatim (signature untouched)."""
    if block.get("type") == "thinking":
        return {
            "provider": "anthropic",
            "type": "thinking",
            "thinking": block.get("thinking"),
            "signature": block.get("signature"),
        }
    if block.get("type") == "redacted_thinking":
        return {"provider": "anthropic", "type": "redacted_thinking", "data": block.get("data")}
    return None


# Anthropic binds a thinking block's signature to the whole request prefix
# (system, tools, every earlier message). Our own compaction or a rebuilt prefix
# invalidates it; the documented recovery drops every thinking block, once.
_REASONING_DROPPED = metrics.get_meter(__name__).create_counter(
    "opencitadel.model_call.reasoning_dropped"
)
_REASONING_TYPES = frozenset({"thinking", "redacted_thinking"})


def _signature_rejected(status: int, body: bytes) -> bool:
    """The specific 400 for a thinking signature bound to a different conversation."""
    if status != 400:
        return False
    try:
        error = json.loads(body).get("error")
    except (ValueError, AttributeError):
        return False
    if not isinstance(error, dict) or error.get("type") != "invalid_request_error":
        return False
    # Only the prefix-binding rejection is recoverable. A tampered or
    # undecryptable signature ("Invalid `signature` in `thinking` block." alone)
    # is a permanent 400 and must surface unchanged.
    message = str(error.get("message") or "")
    return (
        "signature" in message
        and "thinking" in message
        and "bound to a different conversation" in message
    )


def _without_reasoning_blocks(payload: dict[str, Any]) -> dict[str, Any] | None:
    """The same request with every thinking block removed; None if it had none."""
    removed = False
    messages = []
    for message in payload.get("messages") or ():
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list) and any(
            isinstance(block, dict) and block.get("type") in _REASONING_TYPES for block in content
        ):
            removed = True
            message = {
                **message,
                "content": [
                    block
                    for block in content
                    if not (isinstance(block, dict) and block.get("type") in _REASONING_TYPES)
                ],
            }
        messages.append(message)
    return {**payload, "messages": messages} if removed else None


def _drop_reasoning(payload: dict[str, Any]) -> dict[str, Any] | None:
    stripped = _without_reasoning_blocks(payload)
    if stripped is not None:
        _REASONING_DROPPED.add(1, {"reason": "signature_bound_to_different_conversation"})
        logger.warning("Anthropic rejected a replayed thinking signature; retrying without them")
    return stripped


# Thinking compatibility. Newer models 400 on the budget shape, older ones on
# adaptive. The model-family table picks the accepted form before sending; a
# thinking-config 400 the table did not predict is retried once with the other
# form and remembered for this process (per endpoint + model).
_THINKING_ADJUSTED = metrics.get_meter(__name__).create_counter(
    "opencitadel.model_call.thinking_adjusted"
)
_REJECTED_THINKING: dict[tuple[str, str], frozenset[str]] = {}
_LOGGED_THINKING: set[tuple[Any, ...]] = set()
# A shape refusal names a thinking form and says it is unsupported or that the
# type tag does not match. Value errors (budget bounds, max_tokens) and other
# thinking-related 400s are never answered by switching the shape.
_THINKING_FORM_TERMS = ("adaptive", "enabled", "budget_tokens")
_SHAPE_TERMS = ("not supported", "unsupported", "does not match")
_NOT_SHAPE_TERMS = (
    "signature",
    "tool_choice",
    "temperature",
    "top_p",
    "top_k",
    "max_tokens",
    "greater than",
    "less than",
    "at least",
    "at most",
)


def _thinking_config_rejected(status: int, body: bytes) -> bool:
    """A 400 refusing the thinking shape (budget on adaptive-only models or vice versa)."""
    if status != 400:
        return False
    try:
        error = json.loads(body).get("error")
    except (ValueError, AttributeError):
        return False
    if not isinstance(error, dict) or error.get("type") != "invalid_request_error":
        return False
    message = str(error.get("message") or "").lower()
    return (
        "thinking" in message
        and any(term in message for term in _THINKING_FORM_TERMS)
        and any(term in message for term in _SHAPE_TERMS)
        and not any(term in message for term in _NOT_SHAPE_TERMS)
    )


def reset_thinking_compatibility() -> None:
    """Forget learned thinking fallbacks (tests; a process restart does the same)."""
    _REJECTED_THINKING.clear()
    _LOGGED_THINKING.clear()


def _status_error(response: Any) -> httpx.HTTPStatusError:
    """Keep the provider's HTTP status on the cause chain (5xx is retryable upstream)."""
    try:
        request = response.request
    except RuntimeError:
        request = httpx.Request("POST", "https://provider.invalid")
    return httpx.HTTPStatusError(
        f"provider HTTP {response.status_code}", request=request, response=response
    )


class AnthropicLLM(LLM):
    """Anthropic Claude LLM via Messages API (native tool use + streaming)."""

    def __init__(
        self,
        model: ResolvedInferenceModel,
        thinking_enabled: bool = False,
        outbound_policy: OutboundNetworkPolicy = DEFAULT_OUTBOUND_NETWORK_POLICY,
        **kwargs,
    ) -> None:
        self._model = model
        self._model_name = model.model_name
        self._temperature = model.temperature
        self._max_tokens = model.max_output_tokens
        self._capabilities = model.capabilities
        self._thinking_enabled = thinking_enabled
        self._thinking_mode = model.thinking_mode
        self._thinking_budget = model.thinking_budget_tokens
        self._base_url = model.base_url.rstrip("/") or "https://api.anthropic.com"
        self._credential = model.credential
        self._client = create_ssrf_safe_async_client(
            timeout=300,
            outbound_policy=outbound_policy,
        )

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def temperature(self) -> float:
        return self._temperature

    @property
    def max_tokens(self) -> int:
        return self._max_tokens

    @property
    def capabilities(self) -> InferenceCapabilities:
        return self._capabilities

    def _convert_content(self, content: Any) -> Any:
        return openai_content_to_anthropic_parts(content)

    def _convert_messages(self, messages, *, cache_system=True):
        return convert_messages(messages, cache_system=cache_system)

    def _convert_tools(self, tools, *, cache_tools=True):
        return convert_tools(tools, cache_tools=cache_tools)

    def _headers(self, *, prompt_cache: bool = True) -> dict[str, str]:
        headers = {
            "x-api-key": self._credential,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        if prompt_cache:
            headers["anthropic-beta"] = "prompt-caching-2024-07-31"
        return headers

    def _apply_response_schema(
        self,
        payload: dict[str, Any],
        tools: list[dict[str, Any]] | None,
        response_schema: dict[str, Any] | None,
        *,
        cache_tools: bool = True,
    ) -> None:
        if response_schema:
            payload["tools"] = [
                {
                    "name": _SYNTHETIC_RESULT_TOOL,
                    "description": "Emit the final structured result.",
                    "input_schema": response_schema["schema"],
                }
            ]
            if cache_tools:
                payload["tools"][-1]["cache_control"] = {"type": "ephemeral"}
            payload["tool_choice"] = {"type": "tool", "name": _SYNTHETIC_RESULT_TOOL}
        elif tools:
            payload["tools"] = self._convert_tools(tools, cache_tools=cache_tools)

    def _apply_thinking(
        self, payload: dict[str, Any]
    ) -> tuple[dict[str, Any], tuple[dict[str, Any], ThinkingPlan] | None]:
        """The payload to send first, with the thinking context its retry needs.

        The configured mode (``adaptive`` or ``budget``) is mapped to a shape
        the model accepts (``thinking_compat``) and to what this process has
        learned from earlier thinking-config 400s. Thinking requires default
        sampling (no temperature/top_p/top_k) and allows only ``auto``/``none``
        tool choice; a forced tool (including the synthetic structured-output
        tool) fails closed instead of silently not thinking.

        Under replay the learned memory is ignored: the cassette holds the
        effective request, so the form it recorded is the one sent.
        """
        if not self._thinking_enabled or self._thinking_mode is None:
            return payload, None
        transport = current_replay_transport.get()
        learned = _REJECTED_THINKING.get(self._thinking_key, frozenset())
        plan = self._thinking_plan(payload, frozenset() if transport is not None else learned)
        source = "learned" if transport is None and learned else "table"
        sent = self._with_thinking(payload, plan)
        if transport is not None and not transport.expects(sent):
            for rejected in self._fallback_rejections(plan):
                candidate = self._thinking_plan(payload, rejected)
                if transport.expects(self._with_thinking(payload, candidate)):
                    plan, source = candidate, "recorded"
                    sent = self._with_thinking(payload, plan)
                    break
        if plan.form is not None:
            # Thinking actually sent: forced tool choice is refused by the
            # provider, so fail closed before any send.
            choice = payload.get("tool_choice")
            kind = choice.get("type") if isinstance(choice, dict) else choice
            if choice is not None and kind not in {"auto", "none"}:
                raise ValueError("MODEL_THINKING_TOOL_CHOICE_UNSUPPORTED")
        self._note_thinking(plan, source)
        return sent, (payload, plan)

    @property
    def _thinking_key(self) -> tuple[str, str]:
        return (self._base_url, self._model_name)

    def _thinking_plan(self, payload: dict[str, Any], rejected: frozenset[str]) -> ThinkingPlan:
        return plan_thinking(
            self._thinking_mode,
            self._thinking_budget,
            payload["max_tokens"],
            support=thinking_support(self._model_name),
            rejected=rejected,
        )

    @staticmethod
    def _fallback_rejections(plan: ThinkingPlan) -> tuple[frozenset[str], ...]:
        if plan.form is None:
            return ()
        return (frozenset({plan.form}), frozenset({"adaptive", "budget"}))

    def _with_thinking(self, payload: dict[str, Any], plan: ThinkingPlan) -> dict[str, Any]:
        """Thinking needs default sampling; adaptive-only models refuse sampling outright."""
        param = plan.param()
        if param is None and thinking_support(self._model_name) != "adaptive_only":
            return payload
        sent = {
            key: value
            for key, value in payload.items()
            if key not in {"temperature", "top_p", "top_k"}
        }
        if param is not None:
            sent["thinking"] = param
        return sent

    def _learn_rejection(self, form: str | None) -> frozenset[str]:
        """Remember a live thinking-shape refusal for this endpoint and model."""
        key = self._thinking_key
        known = _REJECTED_THINKING.get(key, frozenset())
        if form is not None and current_replay_transport.get() is None:
            known = _REJECTED_THINKING[key] = known | {form}
        return known

    def _note_thinking(self, plan: ThinkingPlan, source: str) -> None:
        if plan.reason is None:
            return
        target = plan.form or "none"
        _THINKING_ADJUSTED.add(
            1,
            {
                "from": str(self._thinking_mode),
                "to": target,
                "reason": plan.reason,
                "source": source,
            },
        )
        key = (*self._thinking_key, self._thinking_mode, target, plan.reason)
        if key not in _LOGGED_THINKING:
            _LOGGED_THINKING.add(key)
            logger.warning(
                "Anthropic model %s: configured thinking %s sent as %s (%s, %s)",
                self._model_name,
                self._thinking_mode,
                target,
                plan.reason,
                source,
            )

    def _thinking_retry(
        self,
        thinking: tuple[dict[str, Any], ThinkingPlan] | None,
        status: int,
        body: bytes,
    ) -> tuple[dict[str, Any], ThinkingPlan] | None:
        """The single compatible resend after a thinking-config 400, or None.

        Live: the provider's message identifies the rejection; the refused form
        is remembered for this process. Replay: the replayed rejection carries
        no message, so the resend happens exactly when the cassette recorded it.
        """
        if thinking is None or thinking[1].form is None or status != 400:
            return None
        base, plan = thinking
        transport = current_replay_transport.get()
        if transport is None:
            if not _thinking_config_rejected(status, body):
                return None
            retry = self._thinking_plan(base, self._learn_rejection(plan.form))
        else:
            for rejected in self._fallback_rejections(plan):
                retry = self._thinking_plan(base, rejected)
                if transport.expects(self._with_thinking(base, retry)):
                    break
            else:
                return None
        if retry.reason is None:
            retry = ThinkingPlan(retry.form, retry.budget_tokens, reason="provider_rejected")
        self._note_thinking(retry, "rejection")
        return self._with_thinking(base, retry), retry

    @staticmethod
    def _usage_from_response(data: dict[str, Any]) -> dict[str, int]:
        return normalize_usage(data.get("usage"), provider="anthropic")

    async def _send(self, payload: dict[str, Any], *, prompt_cache: bool) -> httpx.Response:
        return await physical_send(
            lambda: self._client.post(
                f"{self._base_url}/v1/messages",
                json=payload,
                headers=self._headers(prompt_cache=prompt_cache),
            ),
            payload,
            provider="anthropic",
        )

    async def _post_messages(
        self,
        payload: dict[str, Any],
        *,
        prompt_cache: bool = True,
        thinking: tuple[dict[str, Any], ThinkingPlan] | None = None,
    ) -> httpx.Response:
        response = await self._send(payload, prompt_cache=prompt_cache)
        retry = self._thinking_retry(thinking, response.status_code, response.content)
        if retry is not None:
            # One compatible resend; a second thinking-config rejection is final
            # and is learned too.
            payload, plan = retry
            response = await self._send(payload, prompt_cache=prompt_cache)
            if _thinking_config_rejected(response.status_code, response.content):
                self._learn_rejection(plan.form)
                return response
        if _signature_rejected(response.status_code, response.content):
            stripped = _drop_reasoning(payload)
            if stripped is None:
                return response
            # One retry on the same candidate; a second rejection is final.
            payload = stripped
            response = await self._send(payload, prompt_cache=prompt_cache)
            if _signature_rejected(response.status_code, response.content):
                return response
        if response.status_code >= 400 and prompt_cache:
            logger.warning(
                "Anthropic prompt cache request failed, retry without cache headers/blocks"
            )
            fallback_payload = self._fallback_payload_without_prompt_cache(payload)
            return await physical_send(
                lambda: self._client.post(
                    f"{self._base_url}/v1/messages",
                    json=fallback_payload,
                    headers=self._headers(prompt_cache=False),
                ),
                fallback_payload,
                provider="anthropic",
            )
        return response

    @staticmethod
    def _without_cache_controls(value: Any) -> Any:
        if isinstance(value, list):
            return [AnthropicLLM._without_cache_controls(item) for item in value]
        if isinstance(value, dict):
            return {
                key: AnthropicLLM._without_cache_controls(val)
                for key, val in value.items()
                if key != "cache_control"
            }
        return value

    @staticmethod
    def _fallback_payload_without_prompt_cache(payload: dict[str, Any]) -> dict[str, Any]:
        fallback = AnthropicLLM._without_cache_controls(payload)
        system = fallback.get("system")
        if isinstance(system, list):
            text_parts = [
                str(block.get("text") or "")
                for block in system
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            fallback["system"] = "\n".join(part for part in text_parts if part)
        return fallback

    async def invoke(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        system, converted = self._convert_messages(messages)
        payload: dict[str, Any] = {
            "model": self._model_name,
            "max_tokens": self._max_tokens or 8192,
            "messages": converted,
        }
        if system:
            payload["system"] = system
        if self._temperature is not None:
            payload["temperature"] = self._temperature
        self._apply_response_schema(payload, tools, response_schema)
        if tool_choice and not response_schema:
            payload["tool_choice"] = tool_choice
        payload, thinking = self._apply_thinking(payload)
        response = await self._post_messages(
            payload, **({"thinking": thinking} if thinking is not None else {})
        )
        if response.status_code >= 400:
            raise ServerRequestsError(f"Anthropic API error: {response.text}") from (
                _status_error(response)
            )
        data = response.json()

        content_blocks = data.get("content") or []
        text_parts = []
        tool_calls = []
        reasoning = [item for item in (_reasoning_block(block) for block in content_blocks) if item]
        for block in content_blocks:
            if block.get("type") == "text":
                text_parts.append(block.get("text", ""))
            elif (
                response_schema is not None
                and block.get("type") == "tool_use"
                and block.get("name") == _SYNTHETIC_RESULT_TOOL
            ):
                text_parts.append(json.dumps(block.get("input") or {}, ensure_ascii=False))
            elif block.get("type") == "tool_use":
                tool_calls.append(
                    {
                        "id": block.get("id"),
                        "type": "function",
                        "function": {
                            "name": block.get("name"),
                            "arguments": json.dumps(block.get("input") or {}),
                        },
                    }
                )
        message = {"role": "assistant", "content": "".join(text_parts) or None}
        if tool_calls:
            message["tool_calls"] = tool_calls
        if reasoning:
            message["reasoning_blocks"] = reasoning
        message["_model_revision"] = data.get("model")
        usage = self._usage_from_response(data)
        message["_usage"] = usage
        return message

    async def stream_invoke(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        system, converted = self._convert_messages(messages)
        payload: dict[str, Any] = {
            "model": self._model_name,
            "max_tokens": self._max_tokens or 8192,
            "messages": converted,
            "stream": True,
        }
        if system:
            payload["system"] = system
        if self._temperature is not None:
            payload["temperature"] = self._temperature
        self._apply_response_schema(payload, tools, response_schema)
        if tool_choice and not response_schema:
            payload["tool_choice"] = tool_choice
        payload, thinking = self._apply_thinking(payload)
        synthetic = response_schema is not None

        failed: list[tuple[Any, bytes]] = []
        async for item in self._stream_attempt(payload, synthetic, failed):
            yield item
        if not failed:
            return
        response, body = failed.pop()
        retry = self._thinking_retry(thinking, response.status_code, body)
        if retry is not None:
            # One compatible resend; a second thinking-config rejection is final
            # and is learned too.
            payload, plan = retry
            async for item in self._stream_attempt(payload, synthetic, failed):
                yield item
            if not failed:
                return
            response, body = failed.pop()
            if _thinking_config_rejected(response.status_code, body):
                self._learn_rejection(plan.form)
                raise ServerRequestsError(
                    f"Anthropic API error: {body.decode(errors='ignore')}"
                ) from _status_error(response)
        if _signature_rejected(response.status_code, body):
            stripped = _drop_reasoning(payload)
            if stripped is None:
                raise ServerRequestsError(
                    f"Anthropic API error: {body.decode(errors='ignore')}"
                ) from _status_error(response)
            # One retry on the same candidate; a second rejection is final.
            payload = stripped
            async for item in self._stream_attempt(payload, synthetic, failed):
                yield item
            if not failed:
                return
            response, body = failed.pop()
            if _signature_rejected(response.status_code, body):
                raise ServerRequestsError(
                    f"Anthropic API error: {body.decode(errors='ignore')}"
                ) from _status_error(response)
        fallback_payload = self._fallback_payload_without_prompt_cache(payload)
        async for item in self._stream_attempt(
            fallback_payload, synthetic, failed, prompt_cache=False
        ):
            yield item
        if failed:
            response, body = failed.pop()
            raise ServerRequestsError(
                f"Anthropic API error: {body.decode(errors='ignore')}"
            ) from _status_error(response)

    async def _stream_attempt(
        self,
        payload: dict[str, Any],
        synthetic: bool,
        failed: list[tuple[Any, bytes]],
        *,
        prompt_cache: bool = True,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """One guarded streaming send: items on success, else (response, body) in ``failed``."""
        async with physical_stream(
            self._client,
            f"{self._base_url}/v1/messages",
            payload=payload,
            provider="anthropic",
            headers=self._headers(prompt_cache=prompt_cache),
        ) as response:
            if response.status_code < 400:
                async for item in self._iter_stream_lines(response, synthetic):
                    yield item
                return
            failed.append((response, await response.aread()))

    async def _iter_stream_lines(self, response: httpx.Response, synthetic_schema: bool):
        """Text/reasoning deltas as they arrive; tool calls once, complete, before the finish."""
        raw_usage = {}
        tool_blocks: dict[int, dict[str, Any]] = {}
        # Thinking text and signature accumulate privately per block; the blocks
        # are delivered whole on the terminal chunk, never as display deltas.
        thinking_blocks: dict[int, dict[str, Any]] = {}
        synthetic_result_indexes: set[int] = set()
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            raw = line.removeprefix("data:").strip()
            if not raw or raw == "[DONE]":
                continue
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                logger.debug("忽略无法解析的 Anthropic stream chunk: %s", raw[:200])
                continue
            event_type = event.get("type")
            if event_type == "message_start":
                usage = event.get("message", {}).get("usage") or {}
                raw_usage.update(usage)
            elif event_type == "content_block_start":
                idx = int(event.get("index") or 0)
                block = event.get("content_block") or {}
                reasoning = _reasoning_block(block)
                if reasoning is not None:
                    if reasoning["type"] == "thinking":
                        reasoning["thinking"] = reasoning["thinking"] or ""
                        reasoning["signature"] = reasoning["signature"] or ""
                    thinking_blocks[idx] = reasoning
                elif block.get("type") == "tool_use":
                    if synthetic_schema and block.get("name") == _SYNTHETIC_RESULT_TOOL:
                        synthetic_result_indexes.add(idx)
                        continue
                    tool_blocks[idx] = {
                        "id": block.get("id"),
                        "name": block.get("name"),
                        "arguments": "",
                    }
            elif event_type == "content_block_delta":
                idx = int(event.get("index") or 0)
                delta = event.get("delta") or {}
                delta_type = delta.get("type")
                if delta_type == "text_delta" and delta.get("text"):
                    yield {"content": delta.get("text")}
                elif delta_type in {"thinking_delta", "signature_delta"}:
                    # Raw thinking is not a provider summary field: it stays
                    # private in its block and is never a display delta.
                    target = thinking_blocks.get(idx)
                    if target is not None and target["type"] == "thinking":
                        if delta_type == "signature_delta":
                            target["signature"] += delta.get("signature") or ""
                        else:
                            target["thinking"] += delta.get("thinking") or ""
                elif delta_type == "input_json_delta":
                    partial_json = delta.get("partial_json") or ""
                    if idx in synthetic_result_indexes:
                        if partial_json:
                            yield {"content": partial_json}
                        continue
                    block = tool_blocks.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    block["arguments"] += partial_json
            elif event_type == "message_delta":
                usage = event.get("usage") or {}
                raw_usage.update(usage)
                stop_reason = (event.get("delta") or {}).get("stop_reason")
                if stop_reason:
                    if tool_blocks:
                        yield {
                            "tool_calls": [
                                {
                                    "id": block["id"],
                                    "type": "function",
                                    "function": {
                                        "name": block["name"],
                                        "arguments": block["arguments"] or "{}",
                                    },
                                }
                                for _, block in sorted(tool_blocks.items())
                            ]
                        }
                    terminal: dict[str, Any] = {
                        "finish_reason": _finish_reason(stop_reason, bool(tool_blocks))
                    }
                    if thinking_blocks:
                        terminal["reasoning_blocks"] = [
                            block for _, block in sorted(thinking_blocks.items())
                        ]
                    yield terminal
        yield {"usage": normalize_usage(raw_usage, provider="anthropic")}

    async def aclose(self):
        await self._client.aclose()
