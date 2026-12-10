"""Versioned public-body sanitization shared by immutable capture and safe reads."""

import json
import re

from app.application.execution.view_facts import safe_text
from app.domain.models.resource_pin import ResourceUnavailable

PUBLIC_CONTENT_POLICY = 2

_SECRET_KEY = re.compile(
    r"password|passwd|secret|token|api.?key|authorization|credential|private|storage|(?:^|_)(?:input|result|history)_refs?|policy_snapshot|presigned",
    re.IGNORECASE,
)

_PRIVATE_OBJECT = re.compile(r"execution/(?:inputs|results)/[^\s\"'<>]+", re.IGNORECASE)
_QUOTED_CREDENTIAL = re.compile(
    r"""(?i)(["'](?:password|passwd|secret|token|api[_-]?key|authorization|credential|access_token|refresh_token)["']\s*:\s*)("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
)


def sanitize_content(value, depth=0):
    if depth > 64:
        raise ResourceUnavailable("content nesting exceeds supported depth")
    if isinstance(value, dict):
        return {
            str(key): "[redacted]"
            if _SECRET_KEY.search(str(key))
            else sanitize_content(item, depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [sanitize_content(item, depth + 1) for item in value]
    if isinstance(value, str):
        # Results commonly contain serialized JSON. Preserve the string type,
        # but apply the same nested field contract before free-text scanning.
        if value.lstrip().startswith(("{", "[")):
            try:
                decoded = json.loads(value)
            except (ValueError, RecursionError):
                pass
            else:
                cleaned = sanitize_content(decoded, depth + 1)
                if cleaned != decoded:
                    value = json.dumps(cleaned, ensure_ascii=False)
        value = _QUOTED_CREDENTIAL.sub(lambda match: match[1] + '"[redacted]"', value)
        value = _PRIVATE_OBJECT.sub("[redacted]", value)
        return safe_text(value, limit=len(value))
    if value is None or type(value) in (bool, int, float):
        return value
    raise ResourceUnavailable("unsupported content value")


def without_private_reasoning(value):
    """A model result or context preparation without provider reasoning blocks.

    Thinking text, signatures and encrypted reasoning items are private provider
    state replayed only to the next model request; public content never has them.
    Other values (and other keys named ``reasoning``) are returned unchanged.
    """
    if not isinstance(value, dict):
        return value
    if value.get("kind") == "model" and "reasoning" in value:
        return {key: item for key, item in value.items() if key != "reasoning"}
    compilation = value.get("compilation")
    manifest = compilation.get("manifest") if isinstance(compilation, dict) else None
    if value.get("kind") == "context_prepare" and isinstance(manifest, dict):
        messages = manifest.get("messages")
        if isinstance(messages, list) and any(
            isinstance(message, dict) and "reasoning" in message for message in messages
        ):
            manifest = {
                **manifest,
                "messages": [
                    {key: item for key, item in message.items() if key != "reasoning"}
                    if isinstance(message, dict)
                    else message
                    for message in messages
                ],
            }
            return {**value, "compilation": {**compilation, "manifest": manifest}}
    return value
