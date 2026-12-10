import json
import logging
from collections.abc import AsyncGenerator
from typing import Any

import httpx

from app.application.ports.crypto import OutboundNetworkPolicy
from app.domain.errors import ServerRequestsError
from app.domain.external.llm import LLM
from app.domain.models.inference import InferenceCapabilities, ResolvedInferenceModel
from app.infrastructure.external.llm.base_llm import (
    normalize_usage,
    openai_content_to_gemini_parts,
)
from app.infrastructure.external.llm.dispatch import physical_send, physical_stream
from app.infrastructure.external.llm.structured_output import to_gemini_schema
from app.infrastructure.security.outbound_http import (
    DEFAULT_OUTBOUND_NETWORK_POLICY,
    create_ssrf_safe_async_client,
)

logger = logging.getLogger(__name__)


_FINISH_REASONS = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
}


def _finish_reason(reason: str, has_tool_calls: bool) -> str:
    """Gemini finish reasons in the OpenAI vocabulary the stream contract uses."""
    if reason == "STOP" and has_tool_calls:
        return "tool_calls"
    return _FINISH_REASONS.get(reason, reason.lower())


def _status_error(response: Any) -> httpx.HTTPStatusError:
    """Keep the provider's HTTP status on the cause chain (5xx is retryable upstream)."""
    try:
        request = response.request
    except RuntimeError:
        request = httpx.Request("POST", "https://provider.invalid")
    return httpx.HTTPStatusError(
        f"provider HTTP {response.status_code}", request=request, response=response
    )


class GeminiLLM(LLM):
    """Google Gemini via generateContent API."""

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
        self._base_url = (model.base_url or "https://generativelanguage.googleapis.com").rstrip("/")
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

    def _convert_tools(self, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        declarations = []
        for tool in tools or []:
            fn = tool.get("function", {})
            declarations.append(
                {
                    "name": fn.get("name"),
                    "description": fn.get("description"),
                    "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
                }
            )
        return declarations

    def _convert_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        contents = []
        for msg in messages:
            role = msg.get("role")
            content = msg.get("content")
            if role == "system":
                text = content if isinstance(content, str) else json.dumps(content)
                contents.append({"role": "user", "parts": [{"text": f"[system]\n{text}"}]})
            elif role == "user":
                parts = openai_content_to_gemini_parts(content)
                contents.append({"role": "user", "parts": parts})
            elif role == "assistant":
                parts: list[dict[str, Any]] = []
                text = content if isinstance(content, str) else ""
                if text:
                    parts.append({"text": text})
                for tool_call in msg.get("tool_calls") or []:
                    fn = tool_call.get("function") or {}
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        parsed_args = (
                            json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                        )
                    except json.JSONDecodeError:
                        parsed_args = {}
                    parts.append(
                        {
                            "functionCall": {
                                "name": fn.get("name"),
                                "args": parsed_args or {},
                            }
                        }
                    )
                contents.append({"role": "model", "parts": parts or [{"text": ""}]})
            elif role == "tool":
                tool_text = content if isinstance(content, str) else json.dumps(content)
                contents.append(
                    {
                        "role": "function",
                        "parts": [
                            {
                                "functionResponse": {
                                    "name": msg.get("name") or "tool",
                                    "response": {"result": tool_text},
                                }
                            }
                        ],
                    }
                )
        return contents

    async def invoke(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        contents = self._convert_messages(messages)
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": self._temperature,
                "maxOutputTokens": self._max_tokens or 8192,
            },
        }
        if response_format and response_format.get("type") == "json_object":
            payload["generationConfig"]["responseMimeType"] = "application/json"
        if response_schema and not tools:
            payload["generationConfig"]["responseMimeType"] = "application/json"
            payload["generationConfig"]["responseSchema"] = to_gemini_schema(
                response_schema["model_class"]
            )
        if tools:
            payload["tools"] = [{"functionDeclarations": self._convert_tools(tools)}]
        url = (
            f"{self._base_url}/v1beta/models/"
            f"{self._model_name}:generateContent?key={self._credential}"
        )
        response = await physical_send(
            lambda: self._client.post(url, json=payload), payload, provider="gemini"
        )
        if response.status_code >= 400:
            raise ServerRequestsError(f"Gemini API error: {response.text}") from _status_error(
                response
            )
        data = response.json()

        candidates = data.get("candidates") or []
        if not candidates:
            raise ServerRequestsError("Gemini API returned no candidates")
        parts = candidates[0].get("content", {}).get("parts") or []
        text_parts = []
        tool_calls = []
        for part in parts:
            if "text" in part:
                text_parts.append(part.get("text", ""))
            function_call = part.get("functionCall")
            if function_call:
                tool_calls.append(
                    {
                        "id": f"call_{function_call.get('name', 'tool')}",
                        "type": "function",
                        "function": {
                            "name": function_call.get("name"),
                            "arguments": json.dumps(function_call.get("args") or {}),
                        },
                    }
                )
        message: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
        if tool_calls:
            message["tool_calls"] = tool_calls
        usage_meta = data.get("usageMetadata") or {}
        usage = normalize_usage(usage_meta, provider="gemini")
        message["_usage"] = usage
        message["_model_revision"] = data.get("modelVersion")
        return message

    async def stream_invoke(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        contents = self._convert_messages(messages)
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": self._temperature,
                "maxOutputTokens": self._max_tokens or 8192,
            },
        }
        if response_format and response_format.get("type") == "json_object":
            payload["generationConfig"]["responseMimeType"] = "application/json"
        if response_schema and not tools:
            payload["generationConfig"]["responseMimeType"] = "application/json"
            payload["generationConfig"]["responseSchema"] = to_gemini_schema(
                response_schema["model_class"]
            )
        if tools:
            payload["tools"] = [{"functionDeclarations": self._convert_tools(tools)}]
        url = (
            f"{self._base_url}/v1beta/models/{self._model_name}:"
            f"streamGenerateContent?alt=sse&key={self._credential}"
        )

        raw_usage = {}
        tool_calls: list[dict[str, Any]] = []
        finish_reason: str | None = None
        async with physical_stream(
            self._client, url, payload=payload, provider="gemini"
        ) as response:
            if response.status_code >= 400:
                body = await response.aread()
                raise ServerRequestsError(
                    f"Gemini API error: {body.decode(errors='ignore')}"
                ) from _status_error(response)

            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line.removeprefix("data:").strip()
                if not raw or raw == "[DONE]":
                    continue
                try:
                    chunk = json.loads(raw)
                except json.JSONDecodeError:
                    logger.debug("忽略无法解析的 Gemini stream chunk: %s", raw[:200])
                    continue

                usage_meta = chunk.get("usageMetadata") or {}
                raw_usage.update(usage_meta)

                for candidate in chunk.get("candidates") or []:
                    parts = candidate.get("content", {}).get("parts") or []
                    for part in parts:
                        text = part.get("text")
                        if text:
                            if finish_reason is not None:
                                raise ValueError("stream content follows terminal")
                            yield {"content": text}
                        function_call = part.get("functionCall")
                        if function_call:
                            # Gemini sends each call whole; emit them once at the end.
                            name = function_call.get("name") or "tool"
                            tool_calls.append(
                                {
                                    "id": f"call_{name}_{len(tool_calls)}",
                                    "type": "function",
                                    "function": {
                                        "name": name,
                                        "arguments": json.dumps(function_call.get("args") or {}),
                                    },
                                }
                            )
                    # The final candidate chunk may carry text and finishReason together.
                    if candidate.get("finishReason") and finish_reason is None:
                        finish_reason = candidate["finishReason"]

        if tool_calls:
            yield {"tool_calls": tool_calls}
        if finish_reason is not None:
            yield {"finish_reason": _finish_reason(finish_reason, bool(tool_calls))}
        yield {"usage": normalize_usage(raw_usage, provider="gemini")}

    async def aclose(self):
        await self._client.aclose()
