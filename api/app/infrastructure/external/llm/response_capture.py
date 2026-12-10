"""Redacted provider response objects handed to the dispatch guard for cassettes.

Only the replay-relevant shape leaves the transport: text, tool calls, finish
reason and response model. Ids, headers, raw provider envelopes and reasoning
text never do; reasoning is reduced to a content digest reference. Building the
object is best effort and must never fail a provider call.
"""

import json
import logging
import re

from app.domain.execution.context_models import context_digest

MAX_RESPONSE_BYTES = 1024 * 1024

_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_logger = logging.getLogger(__name__)


def _body(content, tool_calls, finish_reason, model, reasoning):
    body = {
        "content": content,
        "tool_calls": tool_calls,
        "finish_reason": finish_reason if isinstance(finish_reason, str) else None,
        "model": model if isinstance(model, str) else None,
    }
    if reasoning:
        body["reasoning_ref"] = context_digest(reasoning)
    return body


def bounded(body):
    """Drop (never truncate) a response object above the capture cap."""
    if body is None:
        return None
    size = len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode())
    return body if size <= MAX_RESPONSE_BYTES else None


def _first(items, index_key="index"):
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and item.get(index_key, 0) == 0:
            return item
    return {}


def _joined(parts):
    return "".join(parts) if parts else None


def _openai(data):
    choice = _first(data.get("choices"))
    message = choice.get("message") or {}
    reasoning = message.get("reasoning_content") or message.get("reasoning")
    return _body(
        message.get("content"),
        list(message.get("tool_calls") or []),
        choice.get("finish_reason"),
        data.get("model"),
        reasoning if isinstance(reasoning, str) else None,
    )


def _anthropic(data):
    texts, calls, reasoning = [], [], []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            texts.append(block.get("text") or "")
        elif kind == "tool_use":
            calls.append(
                {"id": block.get("id"), "name": block.get("name"), "input": block.get("input")}
            )
        elif kind in {"thinking", "redacted_thinking"}:
            reasoning.append(block.get("thinking") or block.get("data") or "")
    return _body(_joined(texts), calls, data.get("stop_reason"), data.get("model"), reasoning)


def _gemini_parts(parts, texts, calls, reasoning):
    for part in parts or []:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("functionCall"), dict):
            calls.append(part["functionCall"])
        elif isinstance(part.get("text"), str):
            (reasoning if part.get("thought") else texts).append(part["text"])


def _gemini(data):
    candidate = _first(data.get("candidates"))
    texts, calls, reasoning = [], [], []
    _gemini_parts((candidate.get("content") or {}).get("parts"), texts, calls, reasoning)
    return _body(
        _joined(texts),
        calls,
        candidate.get("finishReason"),
        data.get("modelVersion"),
        "".join(reasoning),
    )


def redacted_response(data, provider):
    if not isinstance(data, dict) or not data:
        return None
    if provider == "anthropic":
        return _anthropic(data)
    if provider == "gemini":
        return _gemini(data)
    return _openai(data)


def rejection_shape(response):
    """Status plus a provider error code token; the error message never leaves."""
    status = response.status_code
    code = None
    try:
        error = response.json().get("error")
    except Exception:  # noqa: BLE001 - unread stream / non-JSON body keeps the HTTP code
        error = None
    if isinstance(error, dict):
        for key in ("code", "type", "status"):
            value = error.get(key)
            if isinstance(value, str) and _CODE.fullmatch(value):
                code = value
                break
    return {"status": status, "code": code or f"http_{status}"}


class ResponseAssembler:
    """Fold streamed chunks into the same object shape as a non-streaming send."""

    def __init__(self, provider):
        self.provider = provider
        self.texts, self.reasoning = [], []
        self.calls = {}
        self.finish_reason = self.model = None
        self.size = 0
        self.dropped = False

    def _grow(self, value):
        if isinstance(value, str):
            self.size += len(value)
            self.dropped |= self.size > MAX_RESPONSE_BYTES
        return not self.dropped

    def observe(self, data):
        if self.dropped or not isinstance(data, dict):
            return
        try:
            if self.provider == "anthropic":
                self._anthropic(data)
            elif self.provider == "gemini":
                self._gemini(data)
            else:
                self._openai(data)
        except Exception:  # noqa: BLE001 - capture is best effort, never the send
            _logger.warning("stream response assembly failed")
            self.dropped = True

    def _openai(self, data):
        if isinstance(data.get("model"), str):
            self.model = data["model"]
        for choice in data.get("choices") or []:
            if not isinstance(choice, dict) or choice.get("index", 0) != 0:
                continue
            delta = choice.get("delta") or {}
            if isinstance(delta.get("content"), str) and self._grow(delta["content"]):
                self.texts.append(delta["content"])
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(reasoning, str) and self._grow(reasoning):
                self.reasoning.append(reasoning)
            for call in delta.get("tool_calls") or []:
                slot = self.calls.setdefault(call.get("index", 0), {})
                for key in ("id", "type"):
                    if call.get(key):
                        slot[key] = call[key]
                function = call.get("function") or {}
                target = slot.setdefault("function", {})
                if function.get("name"):
                    target["name"] = function["name"]
                arguments = function.get("arguments")
                if isinstance(arguments, str) and self._grow(arguments):
                    target["arguments"] = target.get("arguments", "") + arguments
            if choice.get("finish_reason"):
                self.finish_reason = choice["finish_reason"]

    def _anthropic(self, data):
        kind = data.get("type")
        if kind == "message_start" and isinstance(data.get("message"), dict):
            self.model = data["message"].get("model", self.model)
        elif kind == "content_block_start" and isinstance(data.get("content_block"), dict):
            block = dict(data["content_block"])
            block.setdefault("partial", "")
            self.calls[data.get("index", len(self.calls))] = block
        elif kind == "content_block_delta":
            block = self.calls.setdefault(data.get("index", 0), {"type": "text", "partial": ""})
            delta = data.get("delta") or {}
            piece = delta.get("text") or delta.get("partial_json") or delta.get("thinking")
            if isinstance(piece, str) and self._grow(piece):
                block["partial"] += piece
        elif kind == "message_delta":
            stop = (data.get("delta") or {}).get("stop_reason")
            if stop:
                self.finish_reason = stop

    def _gemini(self, data):
        if isinstance(data.get("modelVersion"), str):
            self.model = data["modelVersion"]
        candidate = _first(data.get("candidates"))
        parts = (candidate.get("content") or {}).get("parts") or []
        if all(self._grow(part.get("text")) for part in parts if isinstance(part, dict)):
            calls = []
            _gemini_parts(parts, self.texts, calls, self.reasoning)
            for call in calls:
                self.calls[len(self.calls)] = call
        if candidate.get("finishReason"):
            self.finish_reason = candidate["finishReason"]

    def _anthropic_result(self):
        texts, calls, reasoning = [], [], []
        for _, block in sorted(self.calls.items()):
            kind, partial = block.get("type"), block.get("partial", "")
            if kind == "text":
                texts.append((block.get("text") or "") + partial)
            elif kind == "tool_use":
                arguments = json.loads(partial) if partial else block.get("input")
                calls.append({"id": block.get("id"), "name": block.get("name"), "input": arguments})
            elif kind in {"thinking", "redacted_thinking"}:
                reasoning.append((block.get("thinking") or block.get("data") or "") + partial)
        return _body(_joined(texts), calls, self.finish_reason, self.model, reasoning)

    def result(self):
        if self.dropped:
            return None
        try:
            if self.provider == "anthropic":
                body = self._anthropic_result()
            else:
                calls = [call for _, call in sorted(self.calls.items())]
                body = _body(
                    _joined(self.texts),
                    calls,
                    self.finish_reason,
                    self.model,
                    "".join(self.reasoning),
                )
            return bounded(body)
        except Exception:  # noqa: BLE001 - capture is best effort, never the settlement
            _logger.warning("stream response assembly failed")
            return None
