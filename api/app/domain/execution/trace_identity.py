"""Deterministic OpenTelemetry trace/span identity.

Pure functions: the worker and the projector derive the same IDs from kernel
identities, so a W3C ``traceparent`` can be emitted before the projector has
seen the corresponding event.
"""

import hashlib
import re
from typing import Literal
from uuid import UUID

SpanKind = Literal["run", "activity", "invocation", "dispatch", "compaction", "approval"]

TRACE_ID_ZERO = "0" * 32
SPAN_ID_ZERO = "0" * 16

_TRACEPARENT_RE = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}")


def trace_id_for(root_run_id: UUID) -> str:
    digest = hashlib.sha256(b"opencitadel:trace:" + root_run_id.bytes).hexdigest()
    return digest[:32]


def span_id_for(kind: SpanKind, identity: str) -> str:
    digest = hashlib.sha256(f"opencitadel:span:{kind}:{identity}".encode()).hexdigest()
    return digest[:16]


def _check(trace_id: str, span_id: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{32}", trace_id) or trace_id == TRACE_ID_ZERO:
        raise ValueError(f"invalid trace_id: {trace_id!r}")
    if not re.fullmatch(r"[0-9a-f]{16}", span_id) or span_id == SPAN_ID_ZERO:
        raise ValueError(f"invalid span_id: {span_id!r}")


def traceparent(trace_id: str, span_id: str) -> str:
    _check(trace_id, span_id)
    return f"00-{trace_id}-{span_id}-01"


def parse_traceparent(value: str) -> tuple[str, str]:
    match = _TRACEPARENT_RE.fullmatch(value)
    if match is None:
        raise ValueError(f"malformed traceparent: {value!r}")
    trace_id, span_id = match.groups()
    _check(trace_id, span_id)
    return trace_id, span_id
