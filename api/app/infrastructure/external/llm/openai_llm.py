import logging
import sys
from collections.abc import AsyncGenerator
from inspect import isawaitable
from typing import Any

from openai import AsyncOpenAI, OpenAIError

from app.application.ports.crypto import OutboundNetworkPolicy
from app.domain.errors import ServerRequestsError
from app.domain.external.llm import LLM
from app.domain.models.inference import (
    InferenceCapabilities,
    InferenceProvider,
    ResolvedInferenceModel,
)
from app.domain.utils.llm_retry import is_quota_exhausted_error
from app.infrastructure.external.llm.base_llm import (
    MultimodalFallbackMixin,
    _has_multimodal_image_content,
    is_retriable_multimodal_error,
    normalize_usage,
)
from app.infrastructure.external.llm.dispatch import physical_send
from app.infrastructure.external.llm.structured_output import to_openai_strict
from app.infrastructure.observability.llm_metrics import record_multimodal_request
from app.infrastructure.security.outbound_http import (
    DEFAULT_OUTBOUND_NETWORK_POLICY,
    create_ssrf_safe_async_client,
)

logger = logging.getLogger(__name__)

_DEFAULT_TOOL_MODEL = "deepseek-chat"
_DEFAULT_REQUEST_TIMEOUT = 300
_CLIENT_EXTRA_KEYS = frozenset(
    {
        "base_url",
        "api_key",
        "tool_model_name",
        "omit_parallel_tool_calls",
        "thinking_request_params",
        "thinking_extra_body",
        "thinking_model_name",
        "request_timeout",
    }
)
_THINKING_CONFIG_KEYS = frozenset(
    {
        "thinking_request_params",
        "thinking_extra_body",
        "thinking_model_name",
    }
)


def _physical_request_payload(kwargs: dict[str, Any]) -> dict[str, Any]:
    # OpenAI's timeout is an SDK transport option, not part of the provider
    # request body that the budget authority attests before physical dispatch.
    return {key: value for key, value in kwargs.items() if key != "timeout"}


def _native_reasoning(items: list[Any]) -> list[dict[str, Any]]:
    # Opaque encrypted reasoning items, copied verbatim; other providers' never sent.
    return [
        {
            "type": "reasoning",
            "id": item.get("id"),
            "encrypted_content": item.get("encrypted_content"),
        }
        for item in items
        if isinstance(item, dict) and item.get("provider") == "openai"
    ]


def _captured_reasoning(items: Any) -> list[dict[str, Any]]:
    """Encrypted reasoning items a response returned, tagged for later replay."""
    if not isinstance(items, list):
        return []
    return [
        {
            "provider": "openai",
            "type": "reasoning",
            "id": item.get("id"),
            "encrypted_content": item.get("encrypted_content"),
        }
        for item in items
        if isinstance(item, dict)
        and item.get("type") == "reasoning"
        and isinstance(item.get("encrypted_content"), str)
    ]


def openai_wire_messages(
    messages: list[dict[str, Any]], *, reasoning_passthrough: bool = False
) -> list[dict[str, Any]]:
    """Exact native message list; shared with the frozen-context payload check.

    Last-mile guard: OpenAI-compatible APIs reject assistant messages with null
    content. Without reasoning items the output is the input, byte for byte.
    Reasoning items are sent only to a model that declares passthrough: the
    ``reasoning`` key is not a Chat Completions standard field.
    """
    sanitized: list[dict[str, Any]] = []
    for message in messages:
        normalized = dict(message)
        if isinstance(normalized.get("reasoning"), list):
            items = _native_reasoning(normalized.pop("reasoning"))
            if reasoning_passthrough and items and normalized.get("role") == "assistant":
                normalized["reasoning"] = items
        role = normalized.get("role")
        content = normalized.get("content")
        reasoning = normalized.get("reasoning_content")
        tool_calls = normalized.get("tool_calls")
        if role == "assistant":
            if not content and reasoning and not tool_calls:
                normalized["content"] = str(reasoning)
            elif content is None:
                normalized["content"] = ""
        elif role in {"user", "system"} and content is None:
            normalized["content"] = ""
        if role != "assistant":
            normalized.pop("reasoning_content", None)
        sanitized.append(normalized)
    return sanitized


def _resolve_request_model(
    model_name: str,
    tools: list[dict[str, Any]] | None,
    extra: dict[str, Any],
    thinking_enabled: bool = False,
) -> str:
    if tools:
        if model_name == "deepseek-reasoner" or model_name.endswith("-reasoner"):
            return str(extra.get("tool_model_name") or _DEFAULT_TOOL_MODEL)
        return model_name
    if thinking_enabled:
        thinking_model = extra.get("thinking_model_name")
        if thinking_model:
            return str(thinking_model)
    return model_name


def _merge_thinking_request_kwargs(
    request_kwargs: dict[str, Any],
    extra: dict[str, Any],
    thinking_enabled: bool,
) -> None:
    if not thinking_enabled:
        return
    thinking_params = extra.get("thinking_request_params")
    if isinstance(thinking_params, dict):
        request_kwargs.update(thinking_params)
    thinking_body = extra.get("thinking_extra_body")
    if isinstance(thinking_body, dict):
        existing = request_kwargs.get("extra_body")
        if not isinstance(existing, dict):
            existing = {}
        request_kwargs["extra_body"] = {**existing, **thinking_body}


def _format_llm_error(error: Exception, model_name: str) -> str:
    message = str(error)
    if is_quota_exhausted_error(error):
        return f"调用LLM失败: 模型 {model_name} API 配额已耗尽"
    if "Not supported model" in message:
        return (
            f"调用LLM失败: 模型 {model_name} 不被当前 Base URL 支持，"
            f"请在模型管理中检查 Model Name。原始错误: {message}"
        )
    return f"调用LLM失败: {message}"


def _log_response_summary(response: Any, request_model: str) -> None:
    usage = getattr(response, "usage", None)
    usage_text = usage.model_dump() if usage is not None and hasattr(usage, "model_dump") else None
    finish_reason = response.choices[0].finish_reason if response.choices else None
    logger.info(
        "OpenAI客户端返回摘要: model=%s finish_reason=%s usage=%s",
        request_model,
        finish_reason,
        usage_text,
    )


def _resolve_request_timeout(extra: dict[str, Any]) -> float:
    configured = extra.get("request_timeout")
    if configured is None:
        return float(_DEFAULT_REQUEST_TIMEOUT)
    try:
        timeout = float(configured)
        return timeout if timeout > 0 else float(_DEFAULT_REQUEST_TIMEOUT)
    except (TypeError, ValueError):
        logger.warning(
            "无效的 request_timeout=%s，回退默认值 %s", configured, _DEFAULT_REQUEST_TIMEOUT
        )
        return float(_DEFAULT_REQUEST_TIMEOUT)


def _log_multimodal_request_summary(messages: list[dict[str, Any]]) -> None:
    from app.domain.utils.vision_tokens import count_message_image_stats

    image_count, image_bytes, _ = count_message_image_stats(messages)
    if image_count:
        record_multimodal_request(image_bytes=image_bytes, image_count=image_count)
        logger.info(
            "OpenAI多模态请求摘要: message_count=%s image_part_count=%s image_bytes=%s",
            len(messages),
            image_count,
            image_bytes,
        )


def _accumulate_tool_call(pending: dict[int, dict[str, Any]], delta: Any) -> None:
    index = delta.index if isinstance(delta.index, int) else len(pending)
    call = pending.setdefault(
        index, {"id": None, "type": "function", "function": {"name": None, "arguments": ""}}
    )
    if delta.id and not call["id"]:
        call["id"] = delta.id
    function = delta.function
    if function is None:
        return
    if function.name and not call["function"]["name"]:
        call["function"]["name"] = function.name
    if function.arguments:
        call["function"]["arguments"] += function.arguments


class OpenAILLM(MultimodalFallbackMixin, LLM):
    """基于OpenAI SDK/兼容OpenAI格式的LLM调用类（支持OpenAI/Ollama/Azure）"""

    def __init__(
        self,
        config: ResolvedInferenceModel,
        thinking_enabled: bool = False,
        outbound_policy: OutboundNetworkPolicy = DEFAULT_OUTBOUND_NETWORK_POLICY,
        **kwargs,
    ) -> None:
        base_url = config.base_url
        credential = config.credential
        model_name = config.model_name
        temperature = config.temperature
        max_tokens = config.max_output_tokens
        extra = config.extra_params or {}
        self._capabilities = config.capabilities
        self._provider = config.provider
        self._base_url = base_url

        self._extra_params = extra
        self._thinking_enabled = thinking_enabled
        if thinking_enabled and not any(key in extra for key in _THINKING_CONFIG_KEYS):
            logger.warning(
                "会话已开启思考模式，但模型[%s]未配置 thinking 参数模板，将按普通模式请求",
                model_name,
            )
        client_kwargs = {k: v for k, v in extra.items() if k not in _CLIENT_EXTRA_KEYS}
        client_kwargs.update(kwargs)
        client_kwargs.setdefault(
            "http_client",
            create_ssrf_safe_async_client(
                timeout=300,
                outbound_policy=outbound_policy,
            ),
        )
        self._client = AsyncOpenAI(
            base_url=base_url,
            api_key=credential,
            max_retries=0,
            **client_kwargs,
        )
        self._model_name = model_name
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._timeout = _resolve_request_timeout(extra)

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

    async def _create_chat_completion(
        self,
        request_kwargs: dict[str, Any],
        tools: list[dict[str, Any]] | None,
        tool_choice: str | dict[str, Any] | None,
        request_model: str,
    ) -> Any:
        if tools:
            logger.info(
                "调用OpenAI客户端向LLM发起请求并携带工具信息: %s%s%s timeout=%ss",
                request_model,
                f" (配置模型: {self._model_name})" if request_model != self._model_name else "",
                f" thinking={self._thinking_enabled}" if self._thinking_enabled else "",
                self._timeout,
            )
            tool_kwargs: dict[str, Any] = {
                "tools": tools,
                "tool_choice": tool_choice,
            }
            if not self._extra_params.get("omit_parallel_tool_calls"):
                tool_kwargs["parallel_tool_calls"] = True
            return await physical_send(
                lambda: self._client.chat.completions.create(**request_kwargs, **tool_kwargs),
                _physical_request_payload({**request_kwargs, **tool_kwargs}),
                provider="openai",
            )

        logger.info(
            "调用OpenAI客户端向LLM发起请求未携带工具: %s%s timeout=%ss",
            request_model,
            f" thinking={self._thinking_enabled}" if self._thinking_enabled else "",
            self._timeout,
        )
        return await physical_send(
            lambda: self._client.chat.completions.create(**request_kwargs),
            _physical_request_payload(request_kwargs),
            provider="openai",
        )

    def _raise_llm_error(self, error: Exception, request_model: str) -> None:
        error_text = str(error).lower()
        if "timeout" in error_text or "timed out" in error_text:
            logger.error(
                "调用OpenAI客户端超时: model=%s timeout=%ss error=%s",
                request_model,
                self._timeout,
                error,
            )
            raise ServerRequestsError(
                f"调用LLM超时(>{self._timeout}s): 请检查模型服务或减小多模态图片体积"
            ) from error
        logger.error("调用OpenAI客户端发生错误: %s", error)
        raise ServerRequestsError(_format_llm_error(error, request_model)) from error

    async def invoke(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request_model = _resolve_request_model(
            self._model_name,
            tools,
            self._extra_params,
            thinking_enabled=self._thinking_enabled,
        )
        request_kwargs: dict[str, Any] = {
            "model": request_model,
            "messages": openai_wire_messages(
                messages, reasoning_passthrough=self._capabilities.reasoning_passthrough
            ),
            "timeout": self._timeout,
        }
        if self._temperature is not None:
            request_kwargs["temperature"] = self._temperature
        if self._max_tokens is not None and self._max_tokens > 0:
            token_field = (
                "max_completion_tokens"
                if self._provider == InferenceProvider.OPENAI
                and (self._base_url or "").rstrip("/") == "https://api.openai.com/v1"
                and request_model == "gpt-4.1-2025-04-14"
                else "max_tokens"
            )
            request_kwargs[token_field] = self._max_tokens
        if response_schema and not tools and self._structured_output_mode() == "json_schema":
            request_kwargs["response_format"] = to_openai_strict(response_schema["model_class"])
        elif response_schema and not tools and self._structured_output_mode() == "json_object":
            request_kwargs["response_format"] = {"type": "json_object"}
        elif response_format is not None:
            request_kwargs["response_format"] = response_format
        _merge_thinking_request_kwargs(
            request_kwargs,
            self._extra_params,
            thinking_enabled=self._thinking_enabled,
        )
        _log_multimodal_request_summary(messages)

        async def _create_with_kwargs(kwargs: dict[str, Any]):
            return await self._create_chat_completion(
                kwargs,
                tools,
                tool_choice,
                request_model,
            )

        try:
            response = await _create_with_kwargs(request_kwargs)
        except ServerRequestsError:
            raise
        except (OpenAIError, OSError, RuntimeError, ValueError) as error:
            if _has_multimodal_image_content(messages) and is_retriable_multimodal_error(error):
                try:
                    response = await self._apply_multimodal_fallback(
                        error,
                        request_kwargs,
                        _create_with_kwargs,
                    )
                except (OpenAIError, OSError, RuntimeError, ValueError) as retry_error:
                    if retry_error is error:
                        self._raise_llm_error(error, request_model)
                    self._raise_llm_error(retry_error, request_model)
            else:
                self._raise_llm_error(error, request_model)

        if not response.choices:
            raise ServerRequestsError("调用LLM失败: 响应 choices 为空")
        message = response.choices[0].message
        if message is None:
            raise ServerRequestsError("调用LLM失败: 响应 message 为空")
        _log_response_summary(response, request_model)
        result = message.model_dump()
        reasoning = _captured_reasoning(result.get("reasoning"))
        if reasoning:
            result["reasoning_blocks"] = reasoning
        usage = getattr(response, "usage", None)
        if usage is not None:
            raw = usage.model_dump() if hasattr(usage, "model_dump") else dict(usage)
            result["_usage"] = normalize_usage(raw)
        result["_model_revision"] = getattr(response, "model", None)
        return result

    async def stream_invoke(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        request_model = _resolve_request_model(
            self._model_name,
            tools,
            self._extra_params,
            thinking_enabled=self._thinking_enabled,
        )
        request_kwargs: dict[str, Any] = {
            "model": request_model,
            "messages": openai_wire_messages(
                messages, reasoning_passthrough=self._capabilities.reasoning_passthrough
            ),
            "timeout": self._timeout,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if self._temperature is not None:
            request_kwargs["temperature"] = self._temperature
        if self._max_tokens is not None and self._max_tokens > 0:
            token_field = (
                "max_completion_tokens"
                if self._provider == InferenceProvider.OPENAI
                and (self._base_url or "").rstrip("/") == "https://api.openai.com/v1"
                and request_model == "gpt-4.1-2025-04-14"
                else "max_tokens"
            )
            request_kwargs[token_field] = self._max_tokens
        if response_schema and not tools and self._structured_output_mode() == "json_schema":
            request_kwargs["response_format"] = to_openai_strict(response_schema["model_class"])
        elif response_schema and not tools and self._structured_output_mode() == "json_object":
            request_kwargs["response_format"] = {"type": "json_object"}
        elif response_format is not None:
            request_kwargs["response_format"] = response_format
        _merge_thinking_request_kwargs(
            request_kwargs,
            self._extra_params,
            thinking_enabled=self._thinking_enabled,
        )
        _log_multimodal_request_summary(messages)

        tool_kwargs: dict[str, Any] = {}
        if tools:
            tool_kwargs = {
                "tools": tools,
                "tool_choice": tool_choice,
            }
            if not self._extra_params.get("omit_parallel_tool_calls"):
                tool_kwargs["parallel_tool_calls"] = True

        try:
            stream = await physical_send(
                lambda: self._client.chat.completions.create(**request_kwargs, **tool_kwargs),
                _physical_request_payload({**request_kwargs, **tool_kwargs}),
                provider="openai",
            )
        except ServerRequestsError:
            raise
        except (OpenAIError, OSError, RuntimeError, ValueError) as error:
            if _has_multimodal_image_content(messages) and is_retriable_multimodal_error(error):

                async def _create_stream_with_kwargs(kwargs: dict[str, Any]):
                    return await physical_send(
                        lambda: self._client.chat.completions.create(**kwargs, **tool_kwargs),
                        _physical_request_payload({**kwargs, **tool_kwargs}),
                        provider="openai",
                    )

                try:
                    stream = await self._apply_multimodal_fallback(
                        error,
                        request_kwargs,
                        _create_stream_with_kwargs,
                    )
                except (OpenAIError, OSError, RuntimeError, ValueError) as retry_error:
                    if retry_error is error:
                        self._raise_llm_error(error, request_model)
                    self._raise_llm_error(retry_error, request_model)
            else:
                self._raise_llm_error(error, request_model)

        stream_usage: dict[str, int] | None = None
        final_usage_seen = False
        finish_reason: str | None = None
        # Tool-call deltas are partial JSON: accumulate and emit them once, complete.
        pending_calls: dict[int, dict[str, Any]] = {}
        # Encrypted reasoning items are opaque: kept whole, delivered on the terminal.
        reasoning_items: list[dict[str, Any]] = []
        try:
            async for chunk in stream:
                usage = getattr(chunk, "usage", None)
                if usage is not None:
                    if final_usage_seen:
                        raise ValueError("duplicate final stream usage")
                    final_usage_seen = finish_reason is not None
                    raw = usage.model_dump() if hasattr(usage, "model_dump") else dict(usage)
                    stream_usage = normalize_usage(raw)
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                previous_finish = finish_reason
                if choice.finish_reason:
                    if finish_reason is not None:
                        raise ValueError("duplicate stream terminal")
                    finish_reason = choice.finish_reason
                delta = choice.delta
                if delta is None:
                    continue
                payload: dict[str, Any] = {}
                if delta.content:
                    payload["content"] = delta.content
                reasoning = getattr(delta, "reasoning_content", None)
                if reasoning:
                    payload["reasoning_content"] = reasoning
                reasoning_items.extend(_captured_reasoning(getattr(delta, "reasoning", None)))
                if delta.tool_calls:
                    if previous_finish is not None:
                        raise ValueError("stream content follows terminal")
                    for tool_call in delta.tool_calls:
                        _accumulate_tool_call(pending_calls, tool_call)
                if payload:
                    if previous_finish is not None:
                        raise ValueError("stream content follows terminal")
                    yield payload
        finally:
            primary = sys.exception()
            close = getattr(stream, "close", None)
            if close is not None:
                try:
                    closed = close()
                    if isawaitable(closed):
                        await closed
                except BaseException:
                    if primary is None:
                        raise
                    logger.warning("SDK stream close failed during unwind")
        if pending_calls:
            for call in pending_calls.values():
                call["function"]["arguments"] = call["function"]["arguments"] or "{}"
            yield {"tool_calls": [pending_calls[index] for index in sorted(pending_calls)]}
        if finish_reason:
            terminal: dict[str, Any] = {"finish_reason": finish_reason}
            if reasoning_items:
                terminal["reasoning_blocks"] = reasoning_items
            yield terminal
        if stream_usage is not None:
            yield {"usage": stream_usage}

    def _structured_output_mode(self) -> str:
        configured = (
            self._extra_params.get("structured_output")
            or self._capabilities.structured_output
            or "auto"
        )
        if configured != "auto":
            return str(configured)
        if self._provider == InferenceProvider.AZURE:
            return "json_schema"
        if self._provider == InferenceProvider.OPENAI and "openai.com" in (self._base_url or ""):
            return "json_schema"
        return "json_object"

    async def aclose(self):
        await self._client.close()
