"""Reviewer-facing read model over pending execution approvals."""

from __future__ import annotations

from app.application.ports.queries import ApprovalInboxEntry, RunProjectionPort
from app.domain.models.scope import OwnerScope


class ApprovalInboxService:
    """List approvals awaiting (or already resolved by) a reviewer, by scope."""

    def __init__(self, *, run_projection: RunProjectionPort) -> None:
        self._runs = run_projection

    async def list_approvals(
        self,
        *,
        owner_scope: OwnerScope,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
        group_by: str | None = None,
    ) -> tuple[ApprovalInboxEntry, ...]:
        """Newest first; ``group_by="root_run"`` keeps each root Run's tree together.

        Grouped (P3-07): approvals of one root Run (its own and its delegated
        children's) are contiguous, groups ordered by their newest request.
        Every entry carries its lineage and, for a delegated child, the
        parent's delegation brief.
        """
        if group_by not in (None, "root_run"):
            raise ValueError("approvals can only be grouped by root_run")
        return await self._runs.list_approvals(
            owner_scope=owner_scope,
            status=status,
            limit=limit,
            offset=offset,
            **({"group_by": group_by} if group_by else {}),
        )


__all__ = ["ApprovalInboxService"]
