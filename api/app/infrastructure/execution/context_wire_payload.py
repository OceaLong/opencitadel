"""Compare the entire frozen context with its reviewed native transformation."""

import json

from app.infrastructure.external.llm.anthropic_wire import (
    AnthropicMessageOrderError,
    convert_messages,
    convert_tools,
)
from app.infrastructure.external.llm.openai_llm import openai_wire_messages


def context_payload_matches(provider, payload, messages, tools, *, reasoning_passthrough=False):
    if payload.get("functions"):
        return False
    if provider in {"openai", "azure"}:
        return (
            not payload.get("system")
            # Same native transformation as the adapter (identity without reasoning).
            and payload.get("messages")
            == openai_wire_messages(messages, reasoning_passthrough=reasoning_passthrough)
            and (payload.get("tools") or []) == tools
        )
    if provider != "anthropic":
        raise ValueError("CONTEXT_PROVIDER_PROTOCOL_UNSUPPORTED")
    # The general native adapter tolerates invalid historical arguments. A
    # frozen context must never silently replace them with an empty object.
    for message in messages:
        for call in message.get("tool_calls") or []:
            arguments = (call.get("function") or {}).get("arguments")
            try:
                if not isinstance(json.loads(arguments), dict):
                    return False
            except (TypeError, ValueError):
                return False
    # The adapter may retry without prompt caching. Both exact wire forms
    # carry the same evidence and are independently charged by physical_send.
    # After a rejected thinking signature it may also resend once with every
    # reasoning block dropped (never edited): that form is reviewed too.
    variants = [messages]
    if any(message.get("reasoning") for message in messages):
        variants.append(
            [{key: value for key, value in m.items() if key != "reasoning"} for m in messages]
        )
    for candidate in variants:
        for cached in (True, False):
            try:
                system, converted = convert_messages(candidate, cache_system=cached)
            except AnthropicMessageOrderError:
                # The adapter refuses to send this order; never permit it.
                return False
            expected_tools = convert_tools(tools, cache_tools=cached)
            if (
                payload.get("messages") == converted
                and (payload.get("system") or "") == system
                and (payload.get("tools") or []) == expected_tools
            ):
                return True
    return False
