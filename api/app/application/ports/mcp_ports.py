"""MCP client ports: server-initiated input requests and long-running tasks (P3-10).

``McpInputRequestPort`` turns a server's ``elicitation/create`` (2025-11-25)
into a durable input request the Run's requester answers; the future MRTR
``inputRequests`` (2026-07-28) map onto the same port. ``McpTaskPort`` waits
for an experimental MCP Task. The elicitation contract (which schemas may be
asked, how a request is shown, which answers are valid) lives here so the
kernel client, the store and the REST answer path apply the same rules.

A request is untrusted server input: it is never answered automatically, its
text is redacted and bounded, and only flat MCP primitive fields are allowed.
Anything asking for a secret, a credential, a file or a URL is refused
(``MCP_INPUT_NOT_ALLOWED``).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue

from app.domain.services.tools.credential_patterns import scan_for_credentials
from app.domain.services.tools.secret_scanner import scan_and_redact
from app.domain.services.tools.untrusted import normalized_shadow

MCP_INPUT_NOT_ALLOWED = "MCP_INPUT_NOT_ALLOWED"
MCP_ELICITATION_TIMEOUT = "MCP_ELICITATION_TIMEOUT"
# Reserved send-result field (set only by the trusted catalog): the receipt of
# an experimental MCP Task still running; the effect journal records it pending.
MCP_TASK_RECEIPT = "_mcp_task"

# Formats that mean a credential, a file or an out-of-band reference.
_DISALLOWED_FORMATS = frozenset({"password", "binary", "byte", "uri", "uri-reference"})
# What asks for a secret even without a format hint, matched on the
# normalized shadow (see ``_secret_shadow``): words separated by spaces.
_SECRET_WORDS = re.compile(
    r"\b(?:"
    r"pass(?:word|wd|phrase|code)?s?|pwd|pin(?: code| number)?s?|otp|totp|hotp|mfa|2fa|"
    r"one time (?:code|password|pin|passcode)|"
    r"(?:verification|security|auth|authentication|login|sms|confirmation) codes?|"
    r"\d+ digit codes?|codes? (?:we|i) (?:texted|sent|emailed)|"
    r"secrets?|tokens?|api ?keys?|access ?keys?|private ?keys?|secret ?keys?|"
    r"credentials?|cookies?|sessions?|session ?ids?|"
    r"ssn|social security|card ?numbers?|credit ?cards?|cvv|cvc|cvv2|security number"
    r")\b"
)
_SECRET_CJK = re.compile(r"密码|口令|密钥|令牌|验证码|动态码|校验码|凭据|凭证|口令码|身份证号|卡号")
# Lookalikes and leetspeak the shared shadow does not fold (it only covers the
# letters of the UNTRUSTED fence phrase).
_EXTRA_FOLD = str.maketrans(
    {
        "\u0440": "p",
        "\u0420": "p",
        "\u03c1": "p",
        "\u0501": "d",
        "\u051d": "w",
        "\u0461": "w",
        "\u0456": "i",
        "\u0406": "i",
        "\u0458": "j",
        "\u0443": "y",
        "\u04bb": "h",
        "\u043a": "k",
        "\u043c": "m",
        "\u0432": "b",
        "\u0433": "r",
        "\u0438": "u",
        "\u03b9": "i",
        "\u03ba": "k",
        "\u03bd": "v",
        "\u0261": "g",
    }
)
_LEET = str.maketrans(
    {"4": "a", "@": "a", "3": "e", "1": "i", "!": "i", "0": "o", "5": "s", "$": "s", "7": "t"}
)


def _secret_shadow(text: str) -> tuple[str, str]:
    """Normalized copies of untrusted text for secret matching (plain, de-leeted).

    The shared fence shadow (NFKC, format/combining marks dropped, lookalike
    letters folded, lower-cased) plus control characters dropped, camelCase
    split, ``_ . - /`` and whitespace runs as single word boundaries.
    """
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cc")
    text = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)
    shadow, _ = normalized_shadow(text)
    shadow = shadow.translate(_EXTRA_FOLD)
    plain = re.sub(r"[\s_.\-/:]+", " ", shadow).strip()
    # Leetspeak is folded only inside words, so "6-digit" keeps its digit.
    leet = re.sub(r"[a-z0-9@$!]+", lambda m: m.group().translate(_LEET), plain)
    return plain, leet


# Strong terms match anywhere in the separator-free shadow ("newpassword",
# "p.a.s.s.w.o.r.d", "apitoken"); accepted false positives fail closed
# (e.g. "secretary").
_STRONG_TERMS = (
    "password",
    "passwd",
    "passcode",
    "passphrase",
    "token",
    "secret",
    "credential",
    "mnemonic",
    "seedphrase",
    "recoveryphrase",
    "privatekey",
    "apikey",
    "passwort",
    "contrasena",
    "motdepasse",
    "senha",
)
# Non-Latin terms, matched on the unfolded shadow (the lookalike fold would
# rewrite Cyrillic letters).
_NATIVE_TERMS = ("密码", "пароль", "パスワード", "비밀번호", "contraseña")


def _compact(text: str) -> str:
    return re.sub(r"[\W_]+", "", text)


def _native_shadow(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    return "".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf"))


def secret_term(*texts: object) -> str | None:
    """The first term by which an untrusted label or message asks for a secret, else None."""
    for text in texts:
        if not isinstance(text, str) or not text:
            continue
        plain, leet = _secret_shadow(text)
        for shadow in (plain, leet):
            found = _SECRET_WORDS.search(shadow)
            if found:
                return found.group()
            compact = _compact(shadow)
            for term in _STRONG_TERMS:
                if term in compact:
                    return term
            # "accountpin", "userpin": pin as a word suffix.
            for word in shadow.split():
                if word.endswith("pin") and word != "pin":
                    return "pin"
        native = _compact(_native_shadow(text))
        for term in _NATIVE_TERMS:
            if term in native:
                return term
        found = _SECRET_CJK.search(plain)
        if found:
            return found.group()
    return None


def asks_for_secret(*texts: object) -> bool:
    """Whether any untrusted label, option or message asks for a secret or credential."""
    return secret_term(*texts) is not None


def _refuse_secret(*texts: object) -> None:
    term = secret_term(*texts)
    if term is not None:
        raise McpInputNotAllowed("secret_requested", term=term)


_ALLOWED_STRING_FORMATS = frozenset({"email", "date", "date-time"})
_TOP_LEVEL_KEYS = frozenset({"type", "properties", "required", "title", "description", "$schema"})
_PROPERTY_KEYS = frozenset(
    {
        "type",
        "title",
        "description",
        "default",
        "minLength",
        "maxLength",
        "format",
        "enum",
        "enumNames",
        "oneOf",
        "minimum",
        "maximum",
        "items",
        "minItems",
        "maxItems",
    }
)

MAX_MESSAGE_CHARS = 1000
MAX_LABEL_CHARS = 200
MAX_PROPERTIES = 12
MAX_ENUM_VALUES = 50
MAX_SCHEMA_BYTES = 8 * 1024
MAX_ANSWER_STRING_CHARS = 4000
# A server may ask at most this many questions within one tool invocation.
MAX_INPUT_REQUESTS_PER_INVOCATION = 3


class McpInputAnswer(BaseModel):
    """The requester's answer, returned only to the requesting server session."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: Literal["accept", "decline", "cancel"]
    content: dict[str, JsonValue] | None = None


class McpElicitationTimeout(Exception):
    """No answer before the invocation's deadline (or the Run ended): request expired."""


class McpInputNotAllowed(ValueError):
    """The requested schema or the answer is outside the allowed input contract.

    ``term``: for ``secret_requested``, the matched screening term (never the
    value), logged for tuning.
    """

    def __init__(self, reason: str, *, term: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.term = term


@dataclass(frozen=True, slots=True)
class InvocationRef:
    """The tool invocation an MCP call belongs to (bound by the tool.call Activity)."""

    run_id: UUID
    invocation_id: UUID
    activity_id: UUID
    deadline: datetime
    # The Run's owner scope ("team:<id>" / "user:<id>"): elicitation sessions
    # are never shared across scopes.
    scope_key: str | None = None
    # A recovered tool.call whose journal holds a pending experimental MCP
    # Task: the send resumes polling that Task and never calls the tool again.
    resume_task: McpTaskRef | None = None
    # Whether the Run has really ended (cancelled / terminal), read when a Task
    # wait is cancelled: only then is the server Task cancelled. A lease loss
    # or worker shutdown leaves it running for the next claim to resume.
    run_ended: Callable[[], Awaitable[bool]] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class McpTaskRef:
    """An experimental MCP Task started by one ``tools/call`` (journal receipt)."""

    server: str
    task_id: str

    def receipt(self) -> dict[str, str]:
        return {"mcp_server": self.server, "mcp_task_id": self.task_id}

    @classmethod
    def from_receipt(cls, value: object) -> McpTaskRef | None:
        """The Task a journal receipt names; None when it names none (or is malformed)."""
        if not isinstance(value, dict):
            return None
        server, task_id = value.get("mcp_server"), value.get("mcp_task_id")
        if not isinstance(server, str) or not server or not valid_task_id(task_id):
            return None
        return cls(server=server, task_id=task_id)


_TASK_ID = re.compile(r"^[\x21-\x7e]{1,256}$")


def valid_task_id(value: object) -> bool:
    """A server-issued Task id the kernel will store and send back: printable, bounded."""
    return isinstance(value, str) and _TASK_ID.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class McpNegotiation:
    """What one server session negotiated at ``initialize`` (P3-10 negotiation record)."""

    protocol_version: str
    capabilities: dict
    negotiated_at: datetime

    @property
    def capabilities_digest(self) -> str:
        encoded = json.dumps(self.capabilities, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(encoded.encode()).hexdigest()


class McpNegotiationStore(Protocol):
    async def upsert(
        self,
        server_id: str,
        negotiation: McpNegotiation,
        *,
        owner_user_id: str | None,
        team_id: str | None,
    ) -> None:
        """Record the latest negotiation of ``server_id`` (one row per server)."""
        ...

    async def record_tools(self, server_id: str, *, tools_digest: str, list_changed: bool) -> None:
        """Record a (re-)listing of the server's tools; ``list_changed``: after a notification."""
        ...


class McpInputRequestPort(Protocol):
    async def request(
        self,
        *,
        run_id: UUID,
        invocation_id: UUID,
        activity_id: UUID,
        server: str,
        kind: Literal["elicitation"],
        message: str,
        requested_schema: dict,
        deadline: datetime,
    ) -> McpInputAnswer:
        """Persist a pending request, wait for the requester's answer until ``deadline``.

        Raises ``McpElicitationTimeout`` when the deadline passes or the Run
        ends first (the request is then ``expired``).
        """
        ...


class McpTaskPort(Protocol):
    """Experimental MCP Tasks (2025-11-25 SDK) behind one seam.

    The SDK's ``session.experimental`` today; the ``io.modelcontextprotocol/tasks``
    extension (``tasks/get``) later. The client orchestrates locking, polling
    budget and deadlines; this port only speaks the protocol.
    """

    async def start(
        self, session: Any, name: str, arguments: dict, *, ttl_ms: int, meta: dict | None
    ) -> str:
        """Send ``tools/call`` as a Task; returns the server's Task id."""
        ...

    async def status(self, session: Any, task_id: str) -> str:
        """``working`` / ``input_required`` / ``completed`` / ``failed`` / ``cancelled``."""
        ...

    async def result(
        self, session: Any, task_id: str, *, read_timeout: timedelta | None = None
    ) -> Any:
        """The Task's ``CallToolResult`` (blocks server-side until it is terminal)."""
        ...

    async def cancel(self, session: Any, task_id: str) -> None: ...


_current_invocation: ContextVar[InvocationRef | None] = ContextVar(
    "mcp_current_invocation", default=None
)


@contextmanager
def mcp_invocation(ref: InvocationRef | None) -> Iterator[None]:
    token = _current_invocation.set(ref)
    try:
        yield
    finally:
        _current_invocation.reset(token)


def current_mcp_invocation() -> InvocationRef | None:
    return _current_invocation.get()


# Journals a started MCP Task (bound by the effect journal around one send):
# the receipt is durable before any polling, so a claim lost mid-poll is
# resumed by the next claim instead of being unknown.
McpTaskJournal = Callable[[McpTaskRef], Awaitable[None]]
_task_journal: ContextVar[McpTaskJournal | None] = ContextVar("mcp_task_journal", default=None)


@contextmanager
def mcp_task_journal(journal: McpTaskJournal | None) -> Iterator[None]:
    token = _task_journal.set(journal)
    try:
        yield
    finally:
        _task_journal.reset(token)


def current_mcp_task_journal() -> McpTaskJournal | None:
    return _task_journal.get()


def _display_text(value: object, limit: int) -> str:
    """Redacted, control-free, bounded display text of untrusted server input."""
    text = value if isinstance(value, str) else ""
    text = "".join(
        char
        for char in text
        if char in "\n\t" or unicodedata.category(char) not in ("Cc", "Cf", "Co", "Cs")
    )
    text = scan_and_redact(text).text
    return text[:limit]


def sanitize_message(message: object) -> str:
    """Display text of the request message; a message asking for a secret is refused."""
    _refuse_secret(message)
    return _display_text(message, MAX_MESSAGE_CHARS).strip()


def _enum_values(prop: dict) -> list[str] | None:
    if "enum" in prop:
        values = prop["enum"]
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise McpInputNotAllowed("enum_invalid")
        return values
    if "oneOf" in prop:
        options = prop["oneOf"]
        if not isinstance(options, list) or not all(
            isinstance(o, dict) and isinstance(o.get("const"), str) for o in options
        ):
            raise McpInputNotAllowed("enum_invalid")
        return [o["const"] for o in options]
    return None


def _sanitize_property(name: str, prop: object) -> dict:
    if not isinstance(prop, dict) or not set(prop) <= _PROPERTY_KEYS:
        raise McpInputNotAllowed("property_unsupported")
    if prop.get("format") in _DISALLOWED_FORMATS or "contentMediaType" in prop:
        raise McpInputNotAllowed("format_not_allowed")
    _refuse_secret(name, prop.get("title"), prop.get("description"))
    kind = prop.get("type")
    clean: dict[str, Any] = {"type": kind}
    for key in ("title", "description"):
        if isinstance(prop.get(key), str):
            clean[key] = _display_text(prop[key], MAX_LABEL_CHARS)
    if kind == "string":
        if "format" in prop:
            if prop["format"] not in _ALLOWED_STRING_FORMATS:
                raise McpInputNotAllowed("format_not_allowed")
            clean["format"] = prop["format"]
        values = _enum_values(prop)
        if values is not None:
            if not values or len(values) > MAX_ENUM_VALUES:
                raise McpInputNotAllowed("enum_invalid")
            clean["enum"] = _displayed_options(values)
        for key in ("minLength", "maxLength"):
            if key in prop:
                if type(prop[key]) is not int or prop[key] < 0:
                    raise McpInputNotAllowed("property_unsupported")
                clean[key] = min(prop[key], MAX_ANSWER_STRING_CHARS)
    elif kind in ("number", "integer"):
        for key in ("minimum", "maximum"):
            if key in prop:
                value = prop[key]
                if isinstance(value, bool) or not isinstance(value, int | float):
                    raise McpInputNotAllowed("property_unsupported")
                clean[key] = value
    elif kind == "boolean":
        pass
    elif kind == "array":
        items = prop.get("items")
        if not isinstance(items, dict):
            raise McpInputNotAllowed("property_unsupported")
        values = (
            _enum_values({"oneOf": items["anyOf"]}) if "anyOf" in items else _enum_values(items)
        )
        if not values or len(values) > MAX_ENUM_VALUES:
            raise McpInputNotAllowed("enum_invalid")
        shown = _displayed_options(values)
        clean["items"] = {"type": "string", "enum": shown}
        for key in ("minItems", "maxItems"):
            if key in prop:
                if type(prop[key]) is not int or prop[key] < 0:
                    raise McpInputNotAllowed("property_unsupported")
                clean[key] = prop[key]
    else:
        raise McpInputNotAllowed("property_unsupported")
    if "default" in prop:
        default = prop["default"]
        if isinstance(default, str):
            default = _display_text(default, MAX_LABEL_CHARS)
        elif isinstance(default, list):
            default = [
                _display_text(v, MAX_LABEL_CHARS) if isinstance(v, str) else v for v in default
            ]
        try:
            # A default changed by display cleanup (redacted, truncated) is dropped.
            if default != prop["default"]:
                raise McpInputNotAllowed("default_changed")
            validate_value(name, clean, default)
        except McpInputNotAllowed:
            pass
        else:
            clean["default"] = default
    return clean


def _displayed_options(values: list[str]) -> list[str]:
    """Enum options as shown; an option display cleanup would change is refused,
    since it could not be answered back verbatim."""
    _refuse_secret(*values)
    shown = [_display_text(v, MAX_LABEL_CHARS) for v in values]
    if shown != values or len(set(shown)) != len(shown) or any(not v for v in shown):
        raise McpInputNotAllowed("enum_invalid")
    return shown


def sanitize_requested_schema(schema: object) -> dict:
    """The schema as stored and shown, or ``McpInputNotAllowed``.

    Only a flat object of MCP primitive fields (string, number, integer,
    boolean, enum single/multi select) is allowed; credential/file formats,
    ``contentMediaType`` and secret-looking fields are refused.
    """
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise McpInputNotAllowed("schema_unsupported")
    if not set(schema) <= _TOP_LEVEL_KEYS:
        raise McpInputNotAllowed("schema_unsupported")
    try:
        encoded = json.dumps(schema, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise McpInputNotAllowed("schema_unsupported") from error
    if len(encoded.encode()) > MAX_SCHEMA_BYTES:
        raise McpInputNotAllowed("schema_too_large")
    _refuse_secret(schema.get("title"), schema.get("description"))
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not properties or len(properties) > MAX_PROPERTIES:
        raise McpInputNotAllowed("schema_unsupported")
    required = schema.get("required", [])
    if not isinstance(required, list) or not set(required) <= set(properties):
        raise McpInputNotAllowed("schema_unsupported")
    clean_properties = {}
    for name, prop in properties.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name):
            raise McpInputNotAllowed("property_unsupported")
        clean_properties[name] = _sanitize_property(name, prop)
    return {
        "type": "object",
        "properties": clean_properties,
        "required": [name for name in properties if name in required],
    }


def derive_choices(schema: dict) -> list[str]:
    """Clarification-card choices: the options of a single enum field, else free text."""
    properties = schema.get("properties", {})
    if len(properties) == 1:
        (prop,) = properties.values()
        if prop.get("type") == "string" and isinstance(prop.get("enum"), list):
            return list(prop["enum"])
    return []


_EMAIL = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
)
_DATE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})")


def _format_ok(fmt: object, value: str) -> bool:
    """RFC 3339 ``date`` / ``date-time`` (with offset) and a plain addr-spec email."""
    if fmt == "email":
        return bool(_EMAIL.fullmatch(value)) and ".." not in value
    if fmt == "date":
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return False
        try:
            date.fromisoformat(value)
        except ValueError:
            return False
        return True
    if fmt == "date-time":
        if not _DATE_TIME.fullmatch(value):
            return False
        try:
            datetime.fromisoformat(value.replace("z", "Z").replace("t", "T"))
        except ValueError:
            return False
        return True
    return True


def validate_value(name: str, prop: dict, value: object) -> None:
    kind = prop["type"]
    if kind == "string":
        if not isinstance(value, str) or len(value) > MAX_ANSWER_STRING_CHARS:
            raise McpInputNotAllowed(f"invalid:{name}")
        if "enum" in prop and value not in prop["enum"]:
            raise McpInputNotAllowed(f"invalid:{name}")
        if len(value) < prop.get("minLength", 0) or len(value) > prop.get(
            "maxLength", MAX_ANSWER_STRING_CHARS
        ):
            raise McpInputNotAllowed(f"invalid:{name}")
        if not _format_ok(prop.get("format"), value):
            raise McpInputNotAllowed(f"invalid:{name}")
        return
    if kind in ("number", "integer"):
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise McpInputNotAllowed(f"invalid:{name}")
        if isinstance(value, float) and not math.isfinite(value):
            raise McpInputNotAllowed(f"invalid:{name}")
        if kind == "integer" and not (isinstance(value, int) or float(value).is_integer()):
            raise McpInputNotAllowed(f"invalid:{name}")
        if ("minimum" in prop and value < prop["minimum"]) or (
            "maximum" in prop and value > prop["maximum"]
        ):
            raise McpInputNotAllowed(f"invalid:{name}")
        return
    if kind == "boolean":
        if not isinstance(value, bool):
            raise McpInputNotAllowed(f"invalid:{name}")
        return
    if kind == "array":
        allowed = prop["items"]["enum"]
        if (
            not isinstance(value, list)
            or not all(isinstance(item, str) and item in allowed for item in value)
            or len(value) < prop.get("minItems", 0)
            or len(value) > prop.get("maxItems", len(allowed))
        ):
            raise McpInputNotAllowed(f"invalid:{name}")
        return
    raise McpInputNotAllowed(f"invalid:{name}")


def validate_answer(schema: dict, answer: McpInputAnswer) -> McpInputAnswer:
    """An answer that matches the stored schema exactly, or ``McpInputNotAllowed``.

    ``decline``/``cancel`` carry no content; ``accept`` carries only declared
    fields, every required one, each of its declared type; no credential-looking
    value is ever forwarded to the server.
    """
    if answer.action != "accept":
        return McpInputAnswer(action=answer.action)
    content = answer.content or {}
    properties = schema.get("properties", {})
    if not set(content) <= set(properties):
        raise McpInputNotAllowed("unknown_field")
    for name in schema.get("required", []):
        if name not in content:
            raise McpInputNotAllowed(f"missing:{name}")
    for name, value in content.items():
        validate_value(name, properties[name], value)
    if scan_for_credentials(content):
        raise McpInputNotAllowed("credential_in_answer")
    return McpInputAnswer(action="accept", content=dict(content))


__all__ = [
    "MAX_INPUT_REQUESTS_PER_INVOCATION",
    "MCP_ELICITATION_TIMEOUT",
    "MCP_INPUT_NOT_ALLOWED",
    "MCP_TASK_RECEIPT",
    "InvocationRef",
    "McpElicitationTimeout",
    "McpInputAnswer",
    "McpInputNotAllowed",
    "McpInputRequestPort",
    "McpNegotiation",
    "McpNegotiationStore",
    "McpTaskJournal",
    "McpTaskPort",
    "McpTaskRef",
    "asks_for_secret",
    "current_mcp_invocation",
    "current_mcp_task_journal",
    "derive_choices",
    "mcp_invocation",
    "mcp_task_journal",
    "sanitize_message",
    "sanitize_requested_schema",
    "secret_term",
    "valid_task_id",
    "validate_answer",
]
