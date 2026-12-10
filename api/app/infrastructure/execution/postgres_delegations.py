"""``execution_delegations``: a parent Run's delegations, and the cascade adapter (P3-07).

Writes (formal projector, kernel role): ``DelegationStarted`` inserts the row
(``root_run_id`` from the parent chain, ``brief`` from the delegate call's
public arguments on its ``ActivityRequested``), ``DelegationCompleted`` /
``DelegationFailed`` settle it, and the delegating activity's
``ActivityOutcomeUnknown`` marks it ``unknown``. A later attempt of the same
invocation restarts it, as the aggregate does. Rebuilt with the scope.

Reads (API role, tenant RLS): a parent's delegations with each child Run's
projected status, and the briefs the approval inbox shows reviewers.

:class:`PostgresDelegationCascade` delivers the projector's cascade rows: it
revokes the child's grant (``RevokeGrant`` recorded on the child, as
``AgentService.revoke_grant`` does) and writes the child's ``CancelRun`` to the
command inbox.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.execution.command_ingress import run_command_envelope
from app.application.execution.content_sanitization import sanitize_content
from app.application.execution.delegation_cascade import DelegationCascade
from app.domain.execution.commands import CommandContext, RegisteredCommand
from app.domain.execution.events import StoredEvent
from app.domain.execution.run import RunAggregate, RunState
from app.domain.models.authorization import AuthorizationContext
from app.domain.services.tools.credential_patterns import redact_credentials
from app.infrastructure.execution.models import (
    ExecutionDelegationORM,
    ExecutionRunProjectionORM,
)
from app.infrastructure.execution.postgres_inbox import PostgresInbox
from app.infrastructure.execution.postgres_run_principals import PostgresRunPrincipalStore
from app.infrastructure.security.db_authorization import configure_session_authorization

logger = logging.getLogger(__name__)

# The delegate tool caps a brief at 8000 characters; the projection keeps that.
BRIEF_MAX_CHARS = 8000
# Source entity of an evaluation replay Run (ReplayRuntime binds these).
REPLAYED_SOURCE = "evaluation_recorded_case"
_DELEGATION_EVENTS = frozenset(
    {"DelegationStarted", "DelegationCompleted", "DelegationFailed", "ActivityOutcomeUnknown"}
)

_BRIEF_SQL = text("""
SELECT public_payload #>> '{public_data,arguments,brief}'
FROM execution_events
WHERE stream_type = 'run' AND stream_id = :run AND event_type = 'ActivityRequested'
  AND public_payload->>'activity_id' = :activity
ORDER BY stream_version DESC
LIMIT 1
""")


def public_brief(value: object) -> str:
    """A brief as reviewers and the workbench see it: bounded, sanitized, no credential."""
    if not isinstance(value, str):
        return ""
    redacted, _kinds = redact_credentials(value[:BRIEF_MAX_CHARS])
    cleaned = sanitize_content(redacted)
    return cleaned if isinstance(cleaned, str) else ""


async def project_delegation(
    session: AsyncSession,
    event: StoredEvent,
    run_state: RunState,
    *,
    root_run_id,
) -> None:
    """Apply one parent event to its delegation rows (no-op for other events).

    ``root_run_id`` is an awaitable factory: it is resolved only for
    ``DelegationStarted``.
    """
    if event.stream_type != "run" or event.event_type not in _DELEGATION_EVENTS:
        return
    payload = event.public_payload
    if event.event_type == "ActivityOutcomeUnknown":
        await session.execute(
            update(ExecutionDelegationORM)
            .where(
                ExecutionDelegationORM.parent_run_id == run_state.run_id,
                ExecutionDelegationORM.activity_id == UUID(str(payload["activity_id"])),
                ExecutionDelegationORM.status == "started",
            )
            .values(status="unknown")
        )
        return
    delegation_id = UUID(str(payload["delegation_id"]))
    if event.event_type == "DelegationStarted":
        activity_id = UUID(str(payload["activity_id"]))
        brief = await session.scalar(
            _BRIEF_SQL, {"run": str(run_state.run_id), "activity": str(activity_id)}
        )
        values = {
            "delegation_id": delegation_id,
            "root_run_id": await root_run_id(),
            "parent_run_id": run_state.run_id,
            "child_run_id": UUID(str(payload["child_run_id"])),
            "invocation_id": UUID(str(payload["invocation_id"])),
            "activity_id": activity_id,
            "brief": public_brief(brief),
            "budget_fraction": Decimal(str(payload["budget_fraction"])),
            "status": "started",
            "started_at": event.occurred_at,
            "finished_at": None,
            "failure_code": None,
            # Recorded-case Runs replay their delegations (no child is admitted).
            "replayed": run_state.source_entity_type == REPLAYED_SOURCE,
            "owner_user_id": event.owner_user_id,
            "team_id": event.team_id,
        }
        await session.execute(
            pg_insert(ExecutionDelegationORM)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["delegation_id"],
                set_={key: value for key, value in values.items() if key != "delegation_id"},
            )
        )
        return
    failed = event.event_type == "DelegationFailed"
    await session.execute(
        update(ExecutionDelegationORM)
        .where(
            ExecutionDelegationORM.delegation_id == delegation_id,
            ExecutionDelegationORM.parent_run_id == run_state.run_id,
        )
        .values(
            status="failed" if failed else "completed",
            finished_at=event.occurred_at,
            failure_code=str(payload["failure_code"]) if failed else None,
        )
    )


async def read_delegations(session: AsyncSession, run_id: UUID) -> list[dict[str, Any]]:
    """A parent's delegations in start order, with each child Run's projected status.

    RLS scopes both tables; a child without a projection row (refused before
    admission, or not projected yet) has no ``child_status``.
    """
    rows = (
        await session.execute(
            select(
                ExecutionDelegationORM,
                ExecutionRunProjectionORM.status.label("child_status"),
            )
            .outerjoin(
                ExecutionRunProjectionORM,
                ExecutionRunProjectionORM.run_id == ExecutionDelegationORM.child_run_id,
            )
            .where(ExecutionDelegationORM.parent_run_id == run_id)
            .order_by(ExecutionDelegationORM.started_at, ExecutionDelegationORM.delegation_id)
        )
    ).all()
    return [
        {
            "delegation_id": row.ExecutionDelegationORM.delegation_id,
            "root_run_id": row.ExecutionDelegationORM.root_run_id,
            "parent_run_id": row.ExecutionDelegationORM.parent_run_id,
            "child_run_id": row.ExecutionDelegationORM.child_run_id,
            "invocation_id": row.ExecutionDelegationORM.invocation_id,
            "brief": row.ExecutionDelegationORM.brief,
            "budget_fraction": float(row.ExecutionDelegationORM.budget_fraction),
            "status": row.ExecutionDelegationORM.status,
            "child_status": row.child_status,
            "started_at": row.ExecutionDelegationORM.started_at,
            "finished_at": row.ExecutionDelegationORM.finished_at,
            "failure_code": row.ExecutionDelegationORM.failure_code,
            "replayed": row.ExecutionDelegationORM.replayed,
        }
        for row in rows
    ]


async def delegation_briefs(session: AsyncSession, delegation_ids: set[UUID]) -> dict[UUID, str]:
    """delegation_id -> brief, for the approval inbox (RLS-scoped)."""
    if not delegation_ids:
        return {}
    rows = await session.execute(
        select(ExecutionDelegationORM.delegation_id, ExecutionDelegationORM.brief).where(
            ExecutionDelegationORM.delegation_id.in_(delegation_ids)
        )
    )
    return {row.delegation_id: row.brief for row in rows}


class PostgresDelegationCascade:
    """Deliver parent → child cascades (``DelegationCascadePort``) in the child's scope."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        authorization: AuthorizationContext,
        clock=None,
    ) -> None:
        self._session_factory = session_factory
        self._authorization = authorization
        self._clock = clock or (lambda: datetime.now(UTC))

    def _context(self, cascade: DelegationCascade) -> CommandContext:
        return CommandContext(
            owner_user_id=cascade.owner_user_id,
            team_id=cascade.team_id,
            correlation_id=cascade.correlation_id,
            causation_id=cascade.parent_run_id,
            issued_at=self._clock(),
        )

    async def revoke_child_grant(self, cascade: DelegationCascade) -> bool:
        """Revoke the child's live grant and record ``RevokeGrant`` in one transaction.

        Same identities as ``AgentService.revoke_grant`` (a user revocation
        racing the cascade dedupes in the inbox). A send still holding the
        grant past the lock timeout raises ``RunGrantBusyError`` (a RuntimeError).
        """
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            store = PostgresRunPrincipalStore(session)
            try:
                grant = await store.grant_for(cascade.child_run_id, for_update=True)
            except PermissionError as error:
                # A tampered grant row: a delivery failure (retried, then parked).
                raise RuntimeError("child grant integrity check failed") from error
            if grant is None or not await store.revoke(grant.grant_id, cascade.reason):
                await session.rollback()
                return False
            command = RegisteredCommand(
                command_id=uuid5(NAMESPACE_URL, f"opencitadel:grant-revoke:{grant.grant_id}"),
                command_type="RevokeGrant",
                command_schema_version=RunAggregate().command_registry.latest_version(
                    "RevokeGrant"
                ),
                run_id=cascade.child_run_id,
                expected_stream_version=None,
                payload={
                    "grant_id": str(grant.grant_id),
                    "epoch": grant.epoch,
                    "reason": cascade.reason,
                },
            )
            await PostgresInbox(session).receive(
                run_command_envelope(command, self._context(cascade))
            )
            await session.commit()
        return True

    async def submit_cancel(self, cascade: DelegationCascade) -> None:
        if cascade.command is None:
            raise ValueError("cancel cascade has no CancelRun command")
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            await PostgresInbox(session).receive(
                run_command_envelope(cascade.command, self._context(cascade))
            )
            await session.commit()


__all__ = [
    "BRIEF_MAX_CHARS",
    "PostgresDelegationCascade",
    "delegation_briefs",
    "project_delegation",
    "public_brief",
    "read_delegations",
]
