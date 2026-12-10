"""Deterministic secret redaction of model-visible tool text (P4-07).

Tool results (shell/file output, retrieval, MCP/A2A replies, child results)
are scanned before they enter a model context and every secret span is
replaced by ``[REDACTED:<kind>]``. Only the model-visible text changes: the
formal result object, its stored bytes and its digest are never touched, so a
recording keeps the raw result and a replay redacts it again the same way.

Patterns: the P4-06 credential patterns (``credential_patterns``) plus
connection-string passwords and a private-key pattern bounded for this use.
An unterminated key (a ``BEGIN ... PRIVATE KEY`` header without its END line,
e.g. an excerpt cut inside the key) fails closed: everything after the
header up to the end of its JSON string, its fenced body or 65536 characters
is hidden -- never past a closing quote or a fence delimiter. Matching never crosses an UNTRUSTED fence delimiter:
the text is split at the exact delimiters (with their newline, raw or
JSON-escaped) and each segment is redacted on its own, so a redacted fence
stays well formed and ``redact(fence(x)) == fence(redact(x))``. Markers
contain no pattern and no delimiter phrase, so redaction is idempotent.

Every pattern is linear-time (literal or negative-lookbehind start, bounded
quantifiers); text longer than ``MAX_REDACTION_SCAN_CHARS`` is not scanned and
is replaced whole (fails closed). Hits carry kind and span only, never text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.domain.services.tools.credential_patterns import CREDENTIAL_PATTERNS
from app.domain.services.tools.untrusted import UNTRUSTED_END, UNTRUSTED_START

# Context reads are capped at 262144 bytes; fencing and JSON escaping add to it.
MAX_REDACTION_SCAN_CHARS = 524_288
REDACTION_MARKER = "[REDACTED:{kind}]"

# A JSON string body or plain text: escape pairs are consumed whole so an
# escaped quote never ends the run and an unescaped quote always does.
_BODY = r"(?:[^\"\\]|\\[\s\S])"
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----"
    rf"(?:{_BODY}{{0,65536}}?-----END [A-Z ]{{0,40}}PRIVATE KEY-----|{_BODY}{{0,65536}})"
)
_LITERAL_VALUE = r"\\?[\"']?(?P<value>[^;\s\"'<>\\()$`{}]{1,256})(?=\\?[\"']|[;\s\\]|$)"
# (kind, pattern); a pattern with a ``value`` group redacts only that group.
_EXTRA_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pem_private_key", _PRIVATE_KEY),
    # Key kept, value redacted. A value is a literal: optionally quoted (raw or
    # JSON-escaped quotes), ending at a quote, ``;``, whitespace, a backslash
    # or the line end, with no call/variable syntax (``(``, ``$``, backtick),
    # so code (``password = get_password()``, ``X=$(cat f)``) is left alone.
    # ADO/ODBC/JDBC: ``...;Password = v`` / ``...;Pwd=v`` after a ``;``
    # (spaces around ``=`` allowed there).
    (
        "connection_string_password",
        re.compile(r"(?i)(?<=;)[ \t]{0,4}(?:password|pwd)[ \t]{0,4}=[ \t]{0,4}" + _LITERAL_VALUE),
    ),
    # ``password=v`` (never bare ``pwd``: ``PWD=/home/u``) and env/ini keys
    # ending in ``_PASSWORD``/``_PASSWD``/``_SECRET``/``_TOKEN`` (optionally
    # ``export``ed) at a line start, raw or JSON-escaped (``\\n``), e.g. an
    # ``.env`` or ini file inside a fenced JSON result. No whitespace around
    # ``=`` (an assignment with spaces is code).
    (
        "connection_string_password",
        re.compile(
            r"(?im)(?:^|(?<=\\n))(?:export[ \t]{1,4})?"
            r"(?:[a-z0-9_]{0,64}_(?:password|passwd|secret|token)|password|passwd)="
            + _LITERAL_VALUE
        ),
    ),
    # ``redis://:password@host`` (no user name; the P4-06 URL pattern needs one).
    (
        "url_password",
        re.compile(r"(?i)(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,31}://:(?P<value>[^\s@/?#]{1,256})@"),
    ),
)
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    *_EXTRA_PATTERNS,
    # The P4-06 key pattern runs to the end of the text when unterminated;
    # the bounded one above replaces it here.
    *((kind, pattern) for kind, pattern in CREDENTIAL_PATTERNS if kind != "pem_private_key"),
)
_DELIMITERS = re.compile(
    "(?:" + re.escape(UNTRUSTED_START) + r"(?:\n|\\n)?|(?:\n|\\n)?" + re.escape(UNTRUSTED_END) + ")"
)


@dataclass(frozen=True, slots=True)
class SecretHit:
    """One redacted span of the input text: its kind and ``(start, end)``."""

    kind: str
    span: tuple[int, int]


@dataclass(frozen=True, slots=True)
class RedactionResult:
    text: str
    hits: tuple[SecretHit, ...]


def _segment_hits(text: str, start: int, end: int) -> list[SecretHit]:
    segment = text[start:end]
    found: list[tuple[int, int, int, str]] = []
    for order, (kind, pattern) in enumerate(SECRET_PATTERNS):
        for match in pattern.finditer(segment):
            span = match.span("value") if "value" in pattern.groupindex else match.span()
            if span[1] > span[0]:
                found.append((span[0], -span[1], order, kind))
    found.sort()
    merged: list[SecretHit] = []
    for left, negative_right, _order, kind in found:
        left, right = left + start, start - negative_right
        if merged and left < merged[-1].span[1]:
            previous = merged[-1]
            merged[-1] = SecretHit(
                kind=previous.kind, span=(previous.span[0], max(previous.span[1], right))
            )
            continue
        merged.append(SecretHit(kind=kind, span=(left, right)))
    return merged


def scan_and_redact(text: str) -> RedactionResult:
    """``text`` with every secret span replaced, and the spans replaced (input offsets)."""
    if len(text) > MAX_REDACTION_SCAN_CHARS:
        return RedactionResult(
            text=REDACTION_MARKER.format(kind="oversized"),
            hits=(SecretHit(kind="oversized", span=(0, len(text))),),
        )
    hits: list[SecretHit] = []
    position = 0
    for delimiter in _DELIMITERS.finditer(text):
        hits.extend(_segment_hits(text, position, delimiter.start()))
        position = delimiter.end()
    hits.extend(_segment_hits(text, position, len(text)))
    if not hits:
        return RedactionResult(text=text, hits=())
    parts: list[str] = []
    previous = 0
    for hit in hits:
        parts.append(text[previous : hit.span[0]])
        parts.append(REDACTION_MARKER.format(kind=hit.kind))
        previous = hit.span[1]
    parts.append(text[previous:])
    return RedactionResult(text="".join(parts), hits=tuple(hits))


__all__ = [
    "MAX_REDACTION_SCAN_CHARS",
    "REDACTION_MARKER",
    "SECRET_PATTERNS",
    "RedactionResult",
    "SecretHit",
    "scan_and_redact",
]
