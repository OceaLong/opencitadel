"""Deterministic credential patterns for leak blocking (P4-06).

Plaintext integration credentials only exist inside the kernel credential proxy
at physical send. Anything model-visible or persisted -- tool-call arguments,
activity outputs, public progress, projected events -- is scanned with these
patterns before it is produced: a match blocks the send / the tool call, or is
redacted before it is written. A ``secret://`` reference never belongs in
model-visible data either, so references are matched as well.

The patterns are anchored on credential structure (key prefixes, PEM armour,
URL userinfo with a password, JWT segments, well-known key names), never on
loose words such as "token", so ordinary prose, URLs, UUIDs and hashes pass.
A match reports its kind and JSON path only, never the matched text.

Scanning runs synchronously on the event loop over untrusted text, so every
pattern is linear-time: each one starts on a literal or a negative lookbehind
that rules out starting inside a run it could re-scan, and every quantifier in
front of a literal anchor is bounded. Inputs larger than ``MAX_SCAN_CHARS``
are not scanned: blocking paths treat them as a match (``oversized``) and
redaction replaces them whole.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import JsonValue

_TOKEN = r"[A-Za-z0-9._~+/=-]"
# Credential-shaped value: within the next (bounded) run of value characters
# there is a digit and a letter -- plain words and snake_case identifiers fail.
_SHAPED = r"(?=[A-Za-z0-9._~+/=-]{{0,256}}[0-9])(?=[A-Za-z0-9._~+/=-]{{0,256}}[A-Za-z])"

CREDENTIAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws_access_key_id", re.compile(r"(?<![0-9A-Z])(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])")),
    (
        "aws_secret",
        re.compile(
            r"(?i)aws_?secret_?(?:access_?)?key[\"']?[ \t]{0,8}[:=][ \t]{0,8}[\"']?"
            r"[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])"
        ),
    ),
    (
        "gcp_service_account",
        re.compile(r"\"private_key_id\"[ \t\r\n]{0,8}:[ \t\r\n]{0,8}\"[0-9a-fA-F]{16,128}\""),
    ),
    ("azure_connection_string", re.compile(r"AccountKey=[A-Za-z0-9+/]{20,1024}={0,2}")),
    (
        "pem_private_key",
        re.compile(
            r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----"
            r"(?:[\s\S]*?-----END [A-Z ]{0,40}PRIVATE KEY-----|[\s\S]*)"
        ),
    ),
    (
        "jwt",
        re.compile(
            r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
        ),
    ),
    # scheme://user:password@ -- anchored on ``://`` with a bounded scheme (so
    # a long dotted run never re-scans quadratically); userinfo without a
    # password, a port, or an ``@`` later in the path does not match.
    (
        "db_url_credentials",
        re.compile(r"(?i)[a-z0-9+.-]{0,31}://[^\s:/@?#]{1,256}:[^\s@/?#]{1,256}@"),
    ),
    # Credential query parameters only (a bare ``token=`` is a pagination cursor
    # as often as a credential): a value of 16+ chars with digits and letters.
    (
        "url_token",
        re.compile(
            r"(?i)[?&](?:access_token|refresh_token|id_token|api_?key|client_secret)="
            + _SHAPED.format()
            + rf"{_TOKEN}{{16,}}"
        ),
    ),
    (
        "bearer_token",
        re.compile(
            r"(?<![A-Za-z0-9_-])[Bb]earer[ \t]{1,4}"
            + _SHAPED.format()
            # Upper case somewhere, or no underscore in its first 20 characters:
            # a lower-case snake_case identifier is not a bearer token.
            + r"(?=[A-Za-z0-9._~+/=-]{0,256}[A-Z]|[A-Za-z0-9.~+/=-]{20})"
            + rf"{_TOKEN}{{20,}}"
        ),
    ),
    (
        "github_token",
        re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})"),
    ),
    ("slack_token", re.compile(r"(?<![A-Za-z0-9-])xox[abposr]-[A-Za-z0-9-]{10,}")),
    # Provider key shape: 32+ key characters after the prefix with upper case,
    # lower case and digits (``sk-learn-classification-model`` is a package).
    (
        "api_secret_key",
        re.compile(
            r"(?<![A-Za-z0-9_-])sk-(?:ant-(?:api\d\d-)?|proj-)?"
            r"(?=[A-Za-z0-9_-]{0,256}[0-9])(?=[A-Za-z0-9_-]{0,256}[A-Z])"
            r"(?=[A-Za-z0-9_-]{0,256}[a-z])[A-Za-z0-9_-]{32,}"
        ),
    ),
    ("secret_ref", re.compile(r"secret://[^\s\"'<>]*")),
)

_MAX_DEPTH = 64
# Total characters one scan examines (keys and strings); beyond it the value
# is not scanned and fails closed. Production payloads are far smaller
# (tool arguments 64 KiB, public messages 64 KiB, progress 4 KiB).
MAX_SCAN_CHARS = 262_144


@dataclass(frozen=True, slots=True)
class CredentialMatch:
    """One credential found in a value: its kind and JSON path, never its text."""

    kind: str
    path: str


def _string_kinds(text: str) -> list[str]:
    return [kind for kind, pattern in CREDENTIAL_PATTERNS if pattern.search(text)]


def scan_for_credentials(value: JsonValue | object) -> tuple[CredentialMatch, ...]:
    """Every credential pattern hit in a JSON value (keys and strings).

    Values deeper than the supported depth (``nesting``) or larger than
    ``MAX_SCAN_CHARS`` in total (``oversized``) are reported as a match: an
    unscannable value fails closed.
    """
    matches: list[CredentialMatch] = []
    budget = MAX_SCAN_CHARS

    def scan_text(text: str, path: str) -> list[str] | None:
        nonlocal budget
        budget -= len(text)
        if budget < 0:
            matches.append(CredentialMatch(kind="oversized", path=path))
            return None
        return _string_kinds(text)

    def walk(item: object, path: str, depth: int) -> bool:
        if depth > _MAX_DEPTH:
            matches.append(CredentialMatch(kind="nesting", path=path))
            return True
        if isinstance(item, str):
            kinds = scan_text(item, path)
            if kinds is None:
                return False
            matches.extend(CredentialMatch(kind=kind, path=path) for kind in kinds)
        elif isinstance(item, Mapping):
            for key, child in item.items():
                key_kinds = scan_text(key, path) if isinstance(key, str) else []
                if key_kinds is None:
                    return False
                # A credential used as a key never appears in the reported path.
                child_path = f"{path}.[REDACTED]" if key_kinds else f"{path}.{key}"
                matches.extend(CredentialMatch(kind=kind, path=child_path) for kind in key_kinds)
                if not walk(child, child_path, depth + 1):
                    return False
        elif isinstance(item, (list, tuple)):
            for index, child in enumerate(item):
                if not walk(child, f"{path}[{index}]", depth + 1):
                    return False
        return True

    walk(value, "$", 0)
    return tuple(matches)


def redact_text(text: str) -> tuple[str, tuple[str, ...]]:
    """``text`` with every credential span replaced, and the kinds replaced."""
    if len(text) > MAX_SCAN_CHARS:
        return "[REDACTED:oversized]", ("oversized",)
    kinds: list[str] = []
    for kind, pattern in CREDENTIAL_PATTERNS:
        text, count = pattern.subn(f"[REDACTED:{kind}]", text)
        if count:
            kinds.append(kind)
    return text, tuple(kinds)


def redact_credentials(value: object) -> tuple[object, tuple[str, ...]]:
    """A plain-JSON copy of ``value`` with credential spans redacted.

    Returns the redacted value and the kinds found (empty: unchanged). Used
    where a write must still happen (projection, public progress) but the
    plaintext must not be written.
    """
    found: list[str] = []

    def walk(item: object, depth: int) -> object:
        if isinstance(item, str):
            redacted, kinds = redact_text(item)
            found.extend(kinds)
            return redacted
        if depth > _MAX_DEPTH:
            found.append("nesting")
            return "[REDACTED:nesting]"
        if isinstance(item, Mapping):
            result: dict = {}
            for key, child in item.items():
                if isinstance(key, str):
                    key, kinds = redact_text(key)
                    found.extend(kinds)
                result[key] = walk(child, depth + 1)
            return result
        if isinstance(item, (list, tuple)):
            return [walk(child, depth + 1) for child in item]
        return item

    redacted = walk(value, 0)
    if not found:
        return value, ()
    return redacted, tuple(dict.fromkeys(found))


class CredentialLeakBlocked(ValueError):
    """A send was refused before any I/O: its arguments match a credential pattern."""

    code = "CREDENTIAL_LEAK_BLOCKED"

    def __init__(self, kinds: tuple[str, ...]) -> None:
        self.kinds = kinds
        super().__init__(f"{self.code}: arguments match credential pattern(s) {list(kinds)}")


def credential_kinds(matches: tuple[CredentialMatch, ...]) -> tuple[str, ...]:
    return tuple(sorted({match.kind for match in matches}))


__all__ = [
    "CREDENTIAL_PATTERNS",
    "MAX_SCAN_CHARS",
    "CredentialLeakBlocked",
    "CredentialMatch",
    "credential_kinds",
    "redact_credentials",
    "redact_text",
    "scan_for_credentials",
]
