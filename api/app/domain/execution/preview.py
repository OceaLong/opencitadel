"""Tool previews (phase 4): a pure dry run of an exact tool intent.

A tool that declares ``preview_capability`` implements ``preview_<tool>`` and
returns a ``PreviewBody`` without performing the effect. The ``tool.preview``
Activity stores the (sanitized) body in the object store and settles with a
``PreviewResult``; the body's digest is bound into the approval subject (v2)
and recomputed before the send.
"""

from __future__ import annotations

from typing import Literal, Protocol
from uuid import UUID, uuid5

from pydantic import Field, JsonValue

from app.domain.evaluation.configuration import digest
from app.domain.evaluation.dataset import ImmutableModel

PreviewKind = Literal["dry_run", "diff", "plan"]
PREVIEW_SUMMARY_MAX_CHARS = 2048
# Upper bound of one stored preview body (encoded JSON); larger previews fail.
PREVIEW_BODY_MAX_BYTES = 262_144

# Send-time recompute found a different preview: nothing was sent and the
# approval that bound the old preview is superseded (re-approval, decision ⑪).
TOOL_PREVIEW_CHANGED = "TOOL_PREVIEW_CHANGED"
# The preview changed ``PREVIEW_CHANGE_LIMIT`` consecutive times: the intent
# fails instead of being sent for approval again.
TOOL_PREVIEW_UNSTABLE = "TOOL_PREVIEW_UNSTABLE"
PREVIEW_CHANGE_LIMIT = 3


def preview_activity_id(invocation_id: UUID, cycle: int = 0) -> UUID:
    """Identity of an invocation's ``tool.preview`` Activity.

    ``cycle`` counts the re-approvals after a changed preview: cycle 0 keeps
    the original identity ``uuid5(invocation_id, "preview")``; cycle ``n``
    re-previews under ``uuid5(invocation_id, "preview:n")``.
    """
    if not 0 <= cycle < PREVIEW_CHANGE_LIMIT:
        raise ValueError("preview cycle out of range")
    return uuid5(invocation_id, "preview" if cycle == 0 else f"preview:{cycle}")


def preview_cycle_of(invocation_id: UUID, activity_id: UUID) -> int | None:
    """The cycle whose ``tool.preview`` identity ``activity_id`` is, if any."""
    return next(
        (
            cycle
            for cycle in range(PREVIEW_CHANGE_LIMIT)
            if preview_activity_id(invocation_id, cycle) == activity_id
        ),
        None,
    )


class PreviewUnavailable(RuntimeError):
    """The dry run could not be produced; nothing was performed."""

    def __init__(self, reason: str = "preview_unavailable") -> None:
        self.reason = reason
        super().__init__(reason)


class PreviewBody(ImmutableModel):
    """What a tool's ``preview_<tool>`` returns: typed body plus a human summary.

    ``digest`` covers ``kind`` and ``body`` (never the derived summary), so any
    change of the would-be effect -- including the current external state the
    body pins, such as a file's before-hash -- changes it.
    """

    kind: PreviewKind
    summary: str
    body: dict[str, JsonValue]

    @property
    def digest(self) -> str:
        return digest({"kind": self.kind, "body": self.body})


class PreviewResult(ImmutableModel):
    """One settled ``tool.preview``: the stored body's reference and its digest."""

    kind: PreviewKind
    summary: str = Field(max_length=PREVIEW_SUMMARY_MAX_CHARS)
    body_ref: str = Field(min_length=1)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class Previewable(Protocol):
    """A tool pack that can dry-run one of its tools (``preview_<tool>``)."""

    async def preview(self, tool_name: str, **arguments) -> PreviewBody: ...


__all__ = [
    "PREVIEW_BODY_MAX_BYTES",
    "PREVIEW_CHANGE_LIMIT",
    "PREVIEW_SUMMARY_MAX_CHARS",
    "TOOL_PREVIEW_CHANGED",
    "TOOL_PREVIEW_UNSTABLE",
    "PreviewBody",
    "PreviewKind",
    "PreviewResult",
    "PreviewUnavailable",
    "Previewable",
    "preview_activity_id",
    "preview_cycle_of",
]
