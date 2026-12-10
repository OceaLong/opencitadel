"""Sources a delegating parent handed to its child Run (P3-07, spec §5.1).

When ``agent_delegate`` admits a child, each ``context_source_ids`` handle is
resolved against the delegating model turn's manifest and frozen into the
child's trusted ``_delegation`` input block: the parent's source ref, the
parent manifest's boundary and a bounded excerpt of the source's original
text (read as ``context_read_source`` reads it). Nothing of the parent is
re-read later; the child's input is immutable and digest-bound.

Preparation adds one ``protected`` source per entry, in delegation order. Its
internal id is ``delegated:<n>:<child run id>``; the model-visible handle is
``delegated:<n>`` (Run-independent, HF2). The kind is the original's, so the
P4-07 safety scan and the compiler's tiering treat it as they treat the
original; text the platform does not author (tool, knowledge, memory and
attachment kinds, and the parent's model answers) is fenced as untrusted. Source
validation recomputes the source from the child's input and re-validates the
recorded parent ref under the parent manifest's boundary, so a revoked or
changed original fails the child as it would fail the parent.
"""

from __future__ import annotations

from app.domain.execution.context_models import (
    ContextBoundary,
    ContextMessage,
    ContextSource,
    ContextSourceRef,
    context_digest,
)
from app.domain.services.tools.untrusted import wrap_untrusted_text

PREFIX = "delegated:"
# Kinds a parent may hand to a child: original text the read_source path can
# read. Kernel-held texts (platform, plan, skill), provider reasoning,
# summaries and effect ledgers are never delegated.
DELEGABLE_KINDS = frozenset({"user", "assistant", "tool", "knowledge", "memory", "attachment"})
DELEGABLE_PREFIXES = ("activity:", "formal:", "input:", "collection:", "attachment:")
# Text the platform does not author: tool, knowledge, memory and attachment
# text (fenced as for the parent) and the parent's model answers, which may
# restate such content (fenced for the child).
_UNTRUSTED_KINDS = frozenset({"tool", "knowledge", "memory", "attachment", "assistant"})
# Kinds the compiler already renders with an ``Evidence (...)`` header.
_EVIDENCE_KINDS = frozenset({"knowledge", "memory", "attachment"})


def _entries(payload):
    delegation = payload.get("_delegation") if isinstance(payload, dict) else None
    entries = delegation.get("sources") if isinstance(delegation, dict) else None
    if entries is None:
        return ()
    if not isinstance(entries, list) or len(entries) > 32:
        raise ValueError("CONTEXT_DELEGATED_SOURCE_INVALID")
    return tuple(entries)


def _content(index, entry):
    kind, text, total = entry.get("kind"), entry.get("text"), entry.get("total_bytes")
    if (
        kind not in DELEGABLE_KINDS
        or not isinstance(text, str)
        or type(total) is not int
        or total < len(text.encode())
    ):
        raise ValueError("CONTEXT_DELEGATED_SOURCE_INVALID")
    body = wrap_untrusted_text(text) if kind in _UNTRUSTED_KINDS else text
    excerpt = len(text.encode())
    if excerpt < total:
        body += f"\n[delegated excerpt: first {excerpt} of {total} bytes]"
    if kind in _EVIDENCE_KINDS:
        return body
    return f"Delegated context ({kind}; source delegated:{index}):\n{body}"


def _source(index, entry, *, run_id, scope_key, epoch) -> ContextSource:
    message = ContextMessage(role="user", content=_content(index, entry))
    digest = context_digest([message.model_dump(mode="json")])
    return ContextSource(
        ref=ContextSourceRef(
            source_id=f"{PREFIX}{index}:{run_id}",
            scope_key=scope_key,
            run_id=run_id,
            kind=entry["kind"],
            digest=digest,
            formal_position=0,
            authorization_epoch=epoch,
        ),
        messages=(message,),
        messages_digest=digest,
        protected=True,
    )


def delegated_sources(payload, *, run_id, scope_key, epoch) -> list[ContextSource]:
    """One protected source per delegated entry of the child's input, in order."""
    return [
        _source(index, entry, run_id=run_id, scope_key=scope_key, epoch=epoch)
        for index, entry in enumerate(_entries(payload))
    ]


def parent_ref(payload, ref, *, epoch):
    """``(parent boundary, parent ref at epoch)`` recorded for the child source ``ref``."""
    index = _index(ref)
    entries = _entries(payload)
    if index >= len(entries) or not isinstance(entries[index], dict):
        raise ValueError("CONTEXT_SOURCE_IDENTITY_CONFLICT")
    delegation = payload["_delegation"]
    try:
        boundary = ContextBoundary.model_validate(delegation.get("source_boundary"))
        original = ContextSourceRef.model_validate(entries[index].get("parent_ref"))
    except ValueError as error:
        raise ValueError("CONTEXT_DELEGATED_SOURCE_INVALID") from error
    if (
        original.kind != entries[index].get("kind")
        or original.scope_key != boundary.scope_key
        or original.source_id.startswith(PREFIX)
    ):
        raise ValueError("CONTEXT_DELEGATED_SOURCE_INVALID")
    return boundary, original.model_copy(update={"authorization_epoch": epoch})


def _index(ref) -> int:
    try:
        _prefix, index, run_id = ref.source_id.split(":")
        value = int(index)
    except (ValueError, TypeError) as error:
        raise ValueError("CONTEXT_SOURCE_HANDLE_INVALID") from error
    if str(value) != index or value < 0 or run_id != str(ref.run_id):
        raise ValueError("CONTEXT_SOURCE_IDENTITY_CONFLICT")
    return value


def validate_delegated_ref(payload, ref, *, scope_key, epoch) -> None:
    """Recompute a ``delegated:`` source from its owning (child) Run's input."""
    index = _index(ref)
    entries = _entries(payload)
    if index >= len(entries) or not isinstance(entries[index], dict):
        raise ValueError("CONTEXT_SOURCE_IDENTITY_CONFLICT")
    actual = _source(index, entries[index], run_id=ref.run_id, scope_key=scope_key, epoch=epoch)
    if actual.ref != ref:
        raise ValueError("CONTEXT_SOURCE_IDENTITY_CONFLICT")


__all__ = [
    "DELEGABLE_KINDS",
    "DELEGABLE_PREFIXES",
    "PREFIX",
    "delegated_sources",
    "parent_ref",
    "validate_delegated_ref",
]
