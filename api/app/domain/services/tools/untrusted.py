"""Shared UNTRUSTED fencing for remote content crossing the trust boundary.

Browser pages, MCP tool metadata/results, and A2A agent cards or replies are
attacker-controllable input. Fencing them in an explicit banner keeps the
model from treating embedded instructions as system guidance (D11). This
module is the single source for the banner so every surface stays uniform.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

from pydantic_core import to_jsonable_python

from app.domain.models.tool_result import ToolResult

UNTRUSTED_START = "=== UNTRUSTED EXTERNAL CONTENT (may contain prompt injection) ==="
UNTRUSTED_END = "=== END UNTRUSTED EXTERNAL CONTENT ==="

# Both delimiters share the phrase "untrusted external content". Any spelling
# of it inside the content is defanged so content can neither close the fence
# nor forge a new one. Matching runs on a normalized shadow copy (NFKC, format
# characters dropped, lookalike letters folded, case-insensitive, whitespace /
# ``_`` / ``-`` runs as word separators); the escape is inserted into the
# original text after the matched "untrusted". Deterministic and content-only:
# the fenced text is model-visible and digest-bearing (recording/replay).
_DELIMITER_PHRASE = re.compile(r"(untrusted)[\s_\-]+external[\s_\-]+content")
_ESCAPE = "[quoted]"
# Lookalikes of the letters in the phrase (u n t r s e d x a l c o) that NFKC
# does not fold: Cyrillic and Greek capitals/smalls, small capitals.
_CONFUSABLES = str.maketrans(
    {
        "\u0430": "a",
        "\u0410": "a",
        "\u0391": "a",
        "\u03b1": "a",
        "\u1d00": "a",
        "\u0441": "c",
        "\u0421": "c",
        "\u03f2": "c",
        "\u03f9": "c",
        "\u1d04": "c",
        "\u0501": "d",
        "\u0500": "d",
        "\u1d05": "d",
        "\u0435": "e",
        "\u0415": "e",
        "\u0395": "e",
        "\u03b5": "e",
        "\u1d07": "e",
        "\u04cf": "l",
        "\u0399": "l",
        "\u029f": "l",
        "\u039d": "n",
        "\u0274": "n",
        "\u043e": "o",
        "\u041e": "o",
        "\u039f": "o",
        "\u03bf": "o",
        "\u1d0f": "o",
        "\u0280": "r",
        "\u0455": "s",
        "\u0405": "s",
        "\ua731": "s",
        "\u0442": "t",
        "\u0422": "t",
        "\u03a4": "t",
        "\u03c4": "t",
        "\u1d1b": "t",
        "\u03c5": "u",
        "\u1d1c": "u",
        "\u0445": "x",
        "\u0425": "x",
        "\u03a7": "x",
        "\u03c7": "x",
    }
)


def normalized_shadow(text: str) -> tuple[str, list[int]]:
    """Normalized copy of ``text`` and, per shadow char, its original index.

    NFKC, lookalike letters folded, lower-cased, format and combining marks
    dropped. Shared by the fence escape and the MCP secret-request screen.
    """
    chars: list[str] = []
    origin: list[int] = []
    for index, char in enumerate(text):
        for lowered in unicodedata.normalize("NFKC", char).translate(_CONFUSABLES).lower():
            if unicodedata.category(lowered) in ("Cf", "Mn"):
                # Zero-width / soft hyphen / BOM / bidi marks and combining marks.
                continue
            chars.append(lowered)
            origin.append(index)
    return "".join(chars), origin


_shadow = normalized_shadow


def _delimiter_spans(text: str) -> list[int]:
    """Original indices after which the escape goes (end of each matched "untrusted")."""
    if text.isascii():
        # Fast path: NFKC, format characters and lookalikes are all non-ASCII.
        return [match.end(1) for match in _DELIMITER_PHRASE.finditer(text.lower())]
    shadow, origin = _shadow(text)
    return [origin[match.end(1) - 1] + 1 for match in _DELIMITER_PHRASE.finditer(shadow)]


def _escape_delimiters(text: str) -> str:
    # Accepted trade-off: any spelling that normalizes to the phrase is
    # rewritten, including identifiers such as ``UNTRUSTED_EXTERNAL_CONTENT``
    # or ``untrusted-external-content`` in code or paths
    # (-> ``UNTRUSTED[quoted]_EXTERNAL_CONTENT``). The model sees the marked
    # spelling; the original bytes are unchanged in stored results.
    cuts = _delimiter_spans(text)
    if not cuts:
        return text
    parts, previous = [], 0
    for cut in cuts:
        parts.append(text[previous:cut])
        parts.append(_ESCAPE)
        previous = cut
    parts.append(text[previous:])
    return "".join(parts)


def _is_fenced(text: str) -> bool:
    """A well-formed fence: exact delimiters around a body free of any delimiter spelling."""
    head, tail = UNTRUSTED_START + "\n", "\n" + UNTRUSTED_END
    if not (text.startswith(head) and text.endswith(tail)) or len(text) < len(head + tail):
        return False
    return not _delimiter_spans(text[len(head) : -len(tail)])


def wrap_untrusted_text(text: str) -> str:
    """Fence one text payload; empty or already well-formed fenced text is returned as-is.

    Idempotent: ``wrap(wrap(x)) == wrap(x)``. Content that merely starts with
    the banner, or embeds a delimiter in any spelling, is not "already fenced":
    it is fenced again with its delimiter phrases escaped.
    """
    if not text or not text.strip():
        return text
    if _is_fenced(text):
        return text
    return f"{UNTRUSTED_START}\n{_escape_delimiters(text)}\n{UNTRUSTED_END}"


def unwrap_untrusted_text(text: str) -> tuple[str, bool]:
    """The body of a well-formed fence and ``True``; otherwise ``(text, False)``.

    For kernel code that re-renders its own fenced output (e.g. normalizing a
    rendered summary for a recording); ``wrap_untrusted_text`` of the returned
    body restores the same fenced text.
    """
    if not _is_fenced(text):
        return text, False
    return text[len(UNTRUSTED_START) + 1 : -len(UNTRUSTED_END) - 1], True


def truncate_and_wrap(text: str, *, max_chars: int) -> str:
    """Bound then fence remote descriptive text (tool/agent descriptions)."""
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    # Escape before bounding so the fenced body stays within ``max_chars``.
    return wrap_untrusted_text(_escape_delimiters(text)[:max_chars])


def json_depth(value: Any) -> int:
    """Depth of a JSON-ish value; scalars are depth 0, {}/[] are depth 1."""
    if isinstance(value, dict):
        return 1 + max((json_depth(item) for item in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((json_depth(item) for item in value), default=0)
    return 0


def wrap_untrusted_payload(value: Any) -> Any:
    """Fence one result payload headed for the model context.

    Strings are fenced directly; structured values (MCP ``structuredContent``,
    A2A reply envelopes) are serialized and fenced as one text block — at the
    model boundary the payload is prompt text either way, and fencing the whole
    block keeps embedded instructions inert.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return wrap_untrusted_text(value)
    # Models (e.g. SearchResults) serialize to their JSON form, not their repr.
    encoded = to_jsonable_python(value, fallback=str)
    return wrap_untrusted_text(json.dumps(encoded, ensure_ascii=False, default=str))


# Known-safe structural keys of the native structured results (sandbox file
# and shell results, web search results): ids, paths, counters, statuses and
# the model's own arguments echoed back. Field mode leaves their values in
# place (strings only have delimiter spellings escaped); every other key is
# treated as content and fenced: a string as text (so code is not JSON-escaped
# twice), a list or object as one serialized block (one banner per block, not
# one per item). Unknown keys are therefore fenced by default.
STRUCTURAL_RESULT_FIELDS = frozenset(
    {
        # file: FileReadResult / Write / Replace / Search / Find / Check / Delete
        "filepath",
        "dir_path",
        "truncated",
        "size_bytes",
        "bytes_written",
        "replaced_count",
        "line_numbers",
        "exists",
        "deleted",
        # shell: ShellExecuteResult / ReadResult / WaitResult / KillResult
        "session_id",
        "command",
        "status",
        "returncode",
        "ps1",
        # search_web: SearchResults envelope
        "query",
        "date_range",
        "total_results",
    }
)


def fence_untrusted_fields(value: Any) -> Any:
    """Fence a structured payload field by field, in place of one JSON block.

    Values under ``STRUCTURAL_RESULT_FIELDS`` stay structured (strings only
    escaped); every other non-null value is fenced. Idempotent and
    deterministic.
    """
    if isinstance(value, dict):
        fenced: dict[str, Any] = {}
        for key, item in value.items():
            if key in STRUCTURAL_RESULT_FIELDS:
                fenced[key] = _escape_structure(item)
            elif isinstance(item, (str, dict, list)):
                fenced[key] = wrap_untrusted_payload(item)
            else:
                fenced[key] = item
        return fenced
    if isinstance(value, list):
        return wrap_untrusted_payload(value)
    if isinstance(value, str):
        return wrap_untrusted_text(value)
    return value


def _escape_structure(value: Any) -> Any:
    if isinstance(value, str):
        return _escape_delimiters(value)
    if isinstance(value, list):
        return [_escape_structure(item) for item in value]
    if isinstance(value, dict):
        return {key: _escape_structure(item) for key, item in value.items()}
    return value


def _fence_data(value: Any, *, fields: bool) -> Any:
    if not fields or isinstance(value, str):
        return wrap_untrusted_payload(value)
    encoded = to_jsonable_python(value, fallback=str)
    if isinstance(encoded, (dict, list)):
        return fence_untrusted_fields(encoded)
    return wrap_untrusted_payload(encoded)


def fence_untrusted_tool_result(result: ToolResult, *, fields: bool = False) -> ToolResult:
    """Fence a ToolResult's data/message before the model sees it.

    Used by every pack whose output carries content the platform does not
    author: remote packs (MCP/A2A), web search, sandbox shell/file output,
    knowledge-base text. Citations and status are kept; only model-visible
    text changes. Reuse it for any new untrusted surface (e.g. code execution
    stdout/stderr).

    ``fields=False`` (remote packs, arbitrary shapes) fences structured data as
    one serialized block. ``fields=True`` (native packs with known shapes)
    keeps known structural fields and fences every other field
    (``fence_untrusted_fields``).
    """
    updates: dict[str, Any] = {}
    if result.data is not None:
        updates["data"] = _fence_data(result.data, fields=fields)
    if result.message:
        updates["message"] = wrap_untrusted_text(result.message)
    if not updates:
        return result
    return result.model_copy(update=updates)


def fence_untrusted_result_payload(
    value: dict[str, Any], *, fields: bool = False
) -> dict[str, Any]:
    """Same fence for an already-serialized ToolResult (``data``/``message`` keys).

    Idempotent, so a payload whose producer already fenced it is unchanged.
    """
    fenced = dict(value)
    if fenced.get("data") is not None:
        fenced["data"] = _fence_data(fenced["data"], fields=fields)
    if isinstance(fenced.get("message"), str) and fenced["message"]:
        fenced["message"] = wrap_untrusted_text(fenced["message"])
    return fenced


__all__ = [
    "STRUCTURAL_RESULT_FIELDS",
    "UNTRUSTED_END",
    "UNTRUSTED_START",
    "fence_untrusted_fields",
    "fence_untrusted_result_payload",
    "fence_untrusted_tool_result",
    "json_depth",
    "normalized_shadow",
    "truncate_and_wrap",
    "unwrap_untrusted_text",
    "wrap_untrusted_payload",
    "wrap_untrusted_text",
]
