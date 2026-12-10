"""Pure native request transformation shared with context permit validation."""

import json
from itertools import pairwise
from typing import Any

from app.infrastructure.external.llm.base_llm import openai_content_to_anthropic_parts


class AnthropicMessageOrderError(ValueError):
    """The converted request breaks Anthropic's turn rules; it is never sent.

    A request-shape fault, not a provider fault: the resilience layer must not
    count it against a candidate or fail over (any candidate would build the
    same order). ``failure_code`` is what the Activity reports.
    """

    failure_code = "MODEL_MESSAGE_ORDER_INVALID"

    def __init__(self, detail: str):
        super().__init__(self.failure_code)
        self.detail = detail


def _native_reasoning(block: dict[str, Any]) -> dict[str, Any]:
    # Opaque provider evidence: copied field for field, never rewritten.
    if block.get("type") == "redacted_thinking":
        return {"type": "redacted_thinking", "data": block.get("data")}
    return {
        "type": "thinking",
        "thinking": block.get("thinking"),
        "signature": block.get("signature"),
    }


_THINKING_TYPES = frozenset({"thinking", "redacted_thinking"})


def _blocks(content: Any) -> list[Any]:
    """Native content as a block list: text stays text, nothing is dropped."""
    if isinstance(content, list):
        return list(content)
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    return [] if content is None else [content]


def _in_tool_use_order(results: list[dict[str, Any]], previous: Any) -> list[dict[str, Any]]:
    """One round's results in the order of the tool_use blocks they answer."""
    order = [
        block.get("id")
        for block in (previous or {}).get("content") or ()
        if isinstance(block, dict) and block.get("type") == "tool_use"
    ]
    rank = {identity: index for index, identity in enumerate(order)}
    # Stable: a result without a matching tool_use keeps its place after them.
    return sorted(results, key=lambda block: rank.get(block.get("tool_use_id"), len(order)))


def _alternating(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge consecutive same-role turns by concatenating their content blocks.

    A turn that needs no merge keeps its native shape (so existing single-turn
    payloads are byte-identical); a merged turn becomes the concatenation of
    every part, in order.
    """
    merged: list[dict[str, Any]] = []
    for turn in turns:
        if merged and merged[-1]["role"] == turn["role"]:
            last = merged[-1]
            if turn["role"] == "assistant" and any(
                isinstance(block, dict) and block.get("type") in _THINKING_TYPES
                for block in _blocks(turn["content"])
            ):
                # Thinking must lead its assistant turn; merging would move it.
                raise AnthropicMessageOrderError("thinking block would not lead its turn")
            merged[-1] = {
                "role": last["role"],
                "content": _blocks(last["content"]) + _blocks(turn["content"]),
            }
        else:
            merged.append(turn)
    return merged


def _require_order(converted: list[dict[str, Any]]) -> None:
    if not converted:
        raise AnthropicMessageOrderError("no user or assistant message")
    if converted[0]["role"] != "user":
        raise AnthropicMessageOrderError("first message must be user")
    for before, after in pairwise(converted):
        if before["role"] == after["role"]:
            raise AnthropicMessageOrderError("roles must alternate")
    if converted[-1]["role"] != "user":
        # Current models reject assistant prefill: the last turn is the user's.
        raise AnthropicMessageOrderError("last message must be user")


def convert_messages(
    messages: list[dict[str, Any]], *, cache_system: bool = True
) -> tuple[Any, list[dict[str, Any]]]:
    """Neutral messages to Anthropic ``system`` + ``messages``.

    All tool results of one round become ONE user turn (in tool_use order);
    remaining consecutive same-role turns merge by concatenating content parts.
    The result must start and end with ``user`` and alternate, and a thinking
    block must lead its assistant turn; otherwise ``AnthropicMessageOrderError``
    is raised and nothing may be sent.
    """
    system_parts = []
    turns: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []

    def flush_results():
        if results:
            previous = turns[-1] if turns and turns[-1]["role"] == "assistant" else None
            turns.append({"role": "user", "content": _in_tool_use_order(results, previous)})
            results.clear()

    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if role == "tool":
            tool_content = content if isinstance(content, str) else json.dumps(content)
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": msg.get("tool_call_id"),
                    "content": tool_content,
                }
            )
            continue
        flush_results()
        if role == "system":
            system_parts.append(content if isinstance(content, str) else json.dumps(content))
        elif role == "user":
            turns.append({"role": "user", "content": openai_content_to_anthropic_parts(content)})
        elif role == "assistant":
            # Thinking blocks precede the turn's text and tool use. Other
            # providers' reasoning has no meaning here and is never sent.
            blocks: list[dict[str, Any]] = [
                _native_reasoning(block)
                for block in msg.get("reasoning") or ()
                if isinstance(block, dict) and block.get("provider") == "anthropic"
            ]
            text = content if isinstance(content, str) else ""
            if text:
                blocks.append({"type": "text", "text": text})
            for tool_call in msg.get("tool_calls") or []:
                fn = tool_call.get("function") or {}
                raw_args = fn.get("arguments") or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except json.JSONDecodeError:
                    parsed_args = {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": tool_call.get("id"),
                        "name": fn.get("name"),
                        "input": parsed_args or {},
                    }
                )
            turns.append(
                {
                    "role": "assistant",
                    "content": blocks or (content or ""),
                }
            )
    flush_results()
    converted = _alternating(turns)
    _require_order(converted)
    system_text = "\n".join(system_parts)
    if not system_text:
        return "", converted
    if not cache_system:
        return system_text, converted
    return [
        {
            "type": "text",
            "text": system_text,
            "cache_control": {"type": "ephemeral"},
        }
    ], converted


def convert_tools(tools: list[dict[str, Any]], *, cache_tools: bool = True) -> list[dict[str, Any]]:
    result = []
    for tool in tools or []:
        fn = tool.get("function", {})
        result.append(
            {
                "name": fn.get("name"),
                "description": fn.get("description"),
                "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    if cache_tools and result:
        result[-1]["cache_control"] = {"type": "ephemeral"}
    return result
