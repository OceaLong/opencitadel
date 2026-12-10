"""Owner-scoped reads behind the evidence package ``execution/`` directory.

Only API-readable projections are read (Run/Activity/Approval projections, the
formal public event feed, usage facts and captured public content); the event
store itself stays kernel-only. Every query runs under the request's
authorization (RLS) and is additionally bound to the run and its owner scope,
so an auditor's global read can never mix another workspace's rows into a
session's package.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.services.execution_evidence_collector import (
    EvidenceContentRef,
    EvidenceRunRecords,
)
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import OwnerScope, OwnerScopeType
from app.infrastructure.execution.models import (
    ExecutionActivityProjectionORM,
    ExecutionApprovalProjectionORM,
    ExecutionPublicEventORM,
    ExecutionRunProjectionORM,
)
from app.infrastructure.models.execution_view import execution_usage_facts
from app.infrastructure.security.db_authorization import configure_session_authorization


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def _scope_key(scope: OwnerScope) -> str:
    if scope.type == OwnerScopeType.TEAM:
        if not scope.team_id:
            raise ValueError("team scope requires team_id")
        return f"team:{scope.team_id}"
    if scope.team_id is not None:
        raise ValueError("personal scope cannot include team_id")
    return f"user:{scope.user_id}"


def _owned(model, scope: OwnerScope):
    if scope.type == OwnerScopeType.TEAM:
        if not scope.team_id:
            raise ValueError("team scope requires team_id")
        return (model.team_id == scope.team_id,)
    if scope.team_id is not None:
        raise ValueError("personal scope cannot include team_id")
    return (model.owner_user_id == scope.user_id, model.team_id.is_(None))


class PostgresExecutionEvidenceSource:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        authorization: AuthorizationContext | None,
    ) -> None:
        self._session_factory = session_factory
        self._authorization = authorization

    async def run_records(self, *, run_id: str, owner_scope: OwnerScope) -> EvidenceRunRecords:
        run = UUID(run_id)
        key = _scope_key(owner_scope)
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            state = await session.scalar(
                select(ExecutionRunProjectionORM.state).where(
                    ExecutionRunProjectionORM.run_id == run,
                    *_owned(ExecutionRunProjectionORM, owner_scope),
                )
            )
            if state is None:
                return EvidenceRunRecords(
                    state=None, activities=(), approvals=(), usage=(), content_refs=()
                )
            activities = (
                await session.scalars(
                    select(ExecutionActivityProjectionORM)
                    .where(
                        ExecutionActivityProjectionORM.run_id == run,
                        *_owned(ExecutionActivityProjectionORM, owner_scope),
                    )
                    .order_by(ExecutionActivityProjectionORM.activity_id)
                )
            ).all()
            approvals = (
                await session.scalars(
                    select(ExecutionApprovalProjectionORM)
                    .where(
                        ExecutionApprovalProjectionORM.run_id == run,
                        *_owned(ExecutionApprovalProjectionORM, owner_scope),
                    )
                    .order_by(ExecutionApprovalProjectionORM.approval_id)
                )
            ).all()
            usage = (
                (
                    await session.execute(
                        select(execution_usage_facts)
                        .where(
                            execution_usage_facts.c.run_id == run,
                            execution_usage_facts.c.scope_key == key,
                        )
                        .order_by(execution_usage_facts.c.id)
                    )
                )
                .mappings()
                .all()
            )
            content = (
                (
                    await session.execute(
                        text(
                            "SELECT content_id, run_id, activity_id, phase, content_digest, "
                            "byte_length, redacted FROM execution_public_content "
                            "WHERE run_id = :run AND scope_key = :scope "
                            "ORDER BY activity_id, phase, content_digest, content_id"
                        ),
                        {"run": run, "scope": key},
                    )
                )
                .mappings()
                .all()
            )
        return EvidenceRunRecords(
            state=dict(state),
            activities=tuple(
                {
                    "activity_id": str(row.activity_id),
                    "activity_type": row.activity_type,
                    "invocation_id": str(row.invocation_id) if row.invocation_id else None,
                    "status": row.status,
                    "attempt": row.attempt,
                    "failure_code": row.failure_code,
                }
                for row in activities
            ),
            approvals=tuple(
                {
                    "approval_id": str(row.approval_id),
                    "invocation_id": str(row.invocation_id) if row.invocation_id else None,
                    "subject_activity_id": str(row.subject_activity_id),
                    "approval_kind": row.approval_kind,
                    "status": row.status,
                    "decision": row.decision,
                    "decided_by_user_id": row.decided_by_user_id,
                    "requested_at": _iso(row.requested_at),
                    "decided_at": _iso(row.decided_at),
                    "tier": row.tier,
                    "self_approval_permitted": row.self_approval_permitted,
                    "quorum_required": row.quorum_required,
                    "quorum_approvers": list(row.quorum_approvers or []),
                    "matched_policy_ids": list(row.matched_policy_ids or []),
                    "preview_status": row.preview_status,
                }
                for row in approvals
            ),
            usage=tuple(
                {
                    **{
                        name: row[name]
                        for name in (
                            "call_identity",
                            "purpose",
                            "model_revision",
                            "input_tokens",
                            "output_tokens",
                            "cache_read_tokens",
                            "cache_write_tokens",
                            "price_revision",
                            "replayed",
                            "queue_wait_ms",
                            "ttft_ms",
                            "stream_ms",
                            "total_ms",
                        )
                    },
                    "activity_id": str(row["activity_id"]) if row["activity_id"] else None,
                    "cost_usd": str(row["cost_usd"]) if row["cost_usd"] is not None else None,
                    "occurred_at": _iso(row["occurred_at"]),
                }
                for row in usage
            ),
            content_refs=tuple(
                EvidenceContentRef(
                    content_id=str(row["content_id"]),
                    run_id=str(row["run_id"]),
                    activity_id=str(row["activity_id"]),
                    phase=str(row["phase"]),
                    content_digest=str(row["content_digest"]),
                    byte_length=int(row["byte_length"]),
                    redacted=bool(row["redacted"]),
                )
                for row in content
            ),
        )

    async def public_events(
        self, *, run_id: str, owner_scope: OwnerScope, limit: int
    ) -> tuple[dict[str, Any], ...]:
        """Formal feed rows only (``position`` set); progress telemetry is excluded."""
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            rows = (
                await session.scalars(
                    select(ExecutionPublicEventORM)
                    .where(
                        ExecutionPublicEventORM.run_id == UUID(run_id),
                        ExecutionPublicEventORM.position.is_not(None),
                        *_owned(ExecutionPublicEventORM, owner_scope),
                    )
                    .order_by(ExecutionPublicEventORM.position)
                    .limit(limit)
                )
            ).all()
        return tuple(
            {
                "position": row.position,
                "event_id": str(row.event_id),
                "event_type": row.event_type,
                "stream_version": row.stream_version,
                "occurred_at": _iso(row.occurred_at),
                "payload": dict(row.payload),
            }
            for row in rows
        )

    async def content_body(self, *, ref: EvidenceContentRef, owner_scope: OwnerScope) -> str | None:
        """The immutable captured body, bound to its run, scope and digest.

        Deliberately not the workspace content reader's guards
        (``opencitadel_object_reference_guard`` / captured-dependency locks):
        those require the reader to be a member of the owning workspace, while
        the evidence export runs under the auditor/admin role whose RLS read is
        global. The body is already sanitized at capture and is sanitized and
        secret-scanned again by the collector.
        """
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            body = await session.scalar(
                text(
                    "SELECT body FROM execution_public_content "
                    "WHERE content_id = :id AND run_id = :run AND scope_key = :scope "
                    "AND content_digest = :digest"
                ),
                {
                    "id": UUID(ref.content_id),
                    "run": UUID(ref.run_id),
                    "scope": _scope_key(owner_scope),
                    "digest": ref.content_digest,
                },
            )
        return str(body) if body is not None else None


__all__ = ["PostgresExecutionEvidenceSource"]
