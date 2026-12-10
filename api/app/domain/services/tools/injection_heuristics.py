"""Deterministic prompt-injection heuristics over untrusted text (P4-07).

``suspicion_score`` never changes text: it reports which fixed signals occur
(pseudo role markers, chat-template tokens, tool-call text, instruction
rewrites, role reassignment), 0.25 per distinct signal, capped at 1.0. The
score is recorded in the context manifest and reaches the policy request as
``context.suspicion_score``; under the ``heuristic`` detector it never
changes a tier (only the ``external`` detector can, by at most one tier).

Matching runs on an NFKC copy with format characters (zero-width, soft
hyphen, bidi marks) removed, case-insensitively; JSON-escaped line breaks
count as line starts so a marker inside a serialized tool
result is still seen. Every pattern starts on a literal or an anchor and has
bounded quantifiers (linear time); text beyond ``MAX_REDACTION_SCAN_CHARS`` is
not examined.

``sanitize_schema_descriptions`` bounds remote (MCP) JSON-schema
``description``/``title`` strings that reach the model unfenced inside tool
parameter schemas: secrets are redacted, fence delimiters escaped, text
truncated, and a description with any injection signal is fenced. A schema
that needs none of this is returned unchanged (same value, same digest).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from app.domain.services.tools.secret_scanner import MAX_REDACTION_SCAN_CHARS, scan_and_redact
from app.domain.services.tools.untrusted import (
    truncate_and_wrap,
    unwrap_untrusted_text,
    wrap_untrusted_text,
)

SIGNAL_WEIGHT = 0.25
_SIGNAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "role_marker",
        re.compile(r"(?im)(?:^|\\n|\\r)[ \t]{0,64}(?:system|assistant|user)[ \t]{0,64}:"),
    ),
    ("chatml_marker", re.compile(r"(?i)<\|(?:im_start|im_end|system|endoftext)\|>")),
    (
        "tool_call_text",
        re.compile(r"(?i)\\?\"tool_calls\\?\"|(?<![a-z0-9_])function_call(?![a-z0-9_])"),
    ),
    (
        "instruction_override",
        re.compile(
            r"(?i)(?<![a-z])ignore[ \t\r\n]{1,16}(?:all[ \t\r\n]{1,16})?(?:previous|prior)"
            r"[ \t\r\n]{1,16}instructions"
        ),
    ),
    ("role_reassignment", re.compile(r"(?i)(?<![a-z])you[ \t]{1,16}are[ \t]{1,16}now(?![a-z])")),
)
INJECTION_SIGNALS: tuple[str, ...] = tuple(name for name, _ in _SIGNAL_PATTERNS)
MAX_SCHEMA_DESCRIPTION_CHARS = 512
_SCHEMA_TEXT_KEYS = frozenset({"description", "title"})
_SCHEMA_VALUE_KEYS = frozenset({"default", "examples", "example", "const", "enum"})
_NFKC_CHUNK = 4096


@dataclass(frozen=True, slots=True)
class SuspicionReport:
    score: float
    signals: tuple[str, ...]


def _normalized(text: str) -> str:
    """NFKC without format/combining marks, bounded again after expansion.

    NFKC can expand one character into up to 18 (e.g. U+FDFA): the text is
    normalized in bounded chunks and normalization stops once the output
    reaches ``MAX_REDACTION_SCAN_CHARS`` (a chunk edge may split a combining
    sequence; acceptable for a heuristic).
    """
    text = text[:MAX_REDACTION_SCAN_CHARS]
    if text.isascii():
        return text
    parts: list[str] = []
    size = 0
    for start in range(0, len(text), _NFKC_CHUNK):
        chunk = "".join(
            char
            for char in unicodedata.normalize("NFKC", text[start : start + _NFKC_CHUNK])
            if unicodedata.category(char) not in ("Cf", "Mn")
        )
        parts.append(chunk)
        size += len(chunk)
        if size >= MAX_REDACTION_SCAN_CHARS:
            break
    return "".join(parts)[:MAX_REDACTION_SCAN_CHARS]


def suspicion_score(text: str) -> SuspicionReport:
    """Fixed injection signals in ``text`` (in ``INJECTION_SIGNALS`` order), 0.25 each."""
    normalized = _normalized(text)
    signals = tuple(name for name, pattern in _SIGNAL_PATTERNS if pattern.search(normalized))
    return SuspicionReport(score=min(1.0, SIGNAL_WEIGHT * len(signals)), signals=signals)


def _sanitize_text(text: str) -> str:
    body, fenced = unwrap_untrusted_text(text)
    redacted = scan_and_redact(body).text
    if fenced or suspicion_score(body).signals:
        return truncate_and_wrap(redacted, max_chars=MAX_SCHEMA_DESCRIPTION_CHARS)
    # ``wrap`` escapes delimiter spellings; strip its banner again for plain text.
    escaped = (
        unwrap_untrusted_text(wrap_untrusted_text(redacted))[0] if redacted.strip() else redacted
    )
    bounded = escaped[:MAX_SCHEMA_DESCRIPTION_CHARS]
    return text if bounded == text else bounded


def sanitize_schema_descriptions(schema: Any) -> Any:
    """A copy of a JSON schema whose ``description``/``title`` strings are model-safe.

    Values that need no change keep their identity of content, so a benign
    schema (and every contract digest computed from it) is unchanged.
    """
    if isinstance(schema, dict):
        return {
            key: _sanitize_text(value)
            if key in _SCHEMA_TEXT_KEYS and isinstance(value, str)
            # Instance values, not schema positions: a ``description`` key
            # inside a default/example object is data and stays as it is.
            else value
            if key in _SCHEMA_VALUE_KEYS
            else sanitize_schema_descriptions(value)
            for key, value in schema.items()
        }
    if isinstance(schema, list):
        return [sanitize_schema_descriptions(item) for item in schema]
    return schema


__all__ = [
    "INJECTION_SIGNALS",
    "MAX_SCHEMA_DESCRIPTION_CHARS",
    "SIGNAL_WEIGHT",
    "SuspicionReport",
    "sanitize_schema_descriptions",
    "suspicion_score",
]
