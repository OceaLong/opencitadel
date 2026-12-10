"""W3C trace context for outbound tool calls (MCP ``_meta`` / A2A headers).

The worker knows the deterministic span ID of the ``execute_tool`` span the
projector will derive, so remote servers can parent their spans under it
before that span is exported.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol
from uuid import UUID

from app.domain.execution.trace_identity import SpanKind, span_id_for, trace_id_for, traceparent

logger = logging.getLogger(__name__)

current_traceparent: ContextVar[str | None] = ContextVar("current_traceparent", default=None)


class RootRunResolver(Protocol):
    async def resolve(self, run_id: UUID) -> UUID:
        """The root of ``run_id``'s parent chain (the Run itself for a root Run)."""
        ...


async def resolve_root_run_id(resolver: RootRunResolver | None, run_id: UUID) -> UUID:
    """Best-known trace root; falls back to ``run_id`` when resolution is impossible."""
    if resolver is None:
        return run_id
    try:
        return await resolver.resolve(run_id)
    except Exception:
        logger.warning("Trace root resolution failed for Run %s", run_id, exc_info=True)
        return run_id


@contextmanager
def trace_context(*, root_run_id: UUID, kind: SpanKind, identity: str) -> Iterator[str]:
    value = traceparent(trace_id_for(root_run_id), span_id_for(kind, identity))
    token = current_traceparent.set(value)
    try:
        yield value
    finally:
        current_traceparent.reset(token)


def current_traceparent_value() -> str | None:
    return current_traceparent.get()


__all__ = [
    "RootRunResolver",
    "current_traceparent",
    "current_traceparent_value",
    "resolve_root_run_id",
    "trace_context",
]
