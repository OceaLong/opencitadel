"""Queries over formal Run, approval, and resource-build projections."""

import hmac
from collections import defaultdict
from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.execution import activity_types
from app.application.ports.queries import (
    ApprovalCredentialScope,
    ApprovalInboxEntry,
    ResourceBuildView,
    RunHistoryEntry,
)
from app.domain.execution.run import (
    RunState,
    RunStatus,
    validated_run_policy_snapshot,
)
from app.domain.execution.serialization import canonical_state_hash
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import OwnerScope, OwnerScopeType
from app.infrastructure.execution.models import (
    ExecutionActivityProjectionORM,
    ExecutionApprovalProjectionORM,
    ExecutionResourceBuildProjectionORM,
    ExecutionRunProjectionORM,
)
from app.infrastructure.security.db_authorization import configure_session_authorization


class PostgresRunProjection:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        authorization: AuthorizationContext | None,
    ) -> None:
        self._session_factory = session_factory
        self._authorization = authorization

    async def latest_active_run_id(
        self,
        *,
        source_entity_type: str,
        source_entity_id: str,
        owner_scope: OwnerScope,
    ) -> UUID | None:
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            return await session.scalar(
                select(ExecutionRunProjectionORM.run_id)
                .where(
                    ExecutionRunProjectionORM.source_entity_type == source_entity_type,
                    ExecutionRunProjectionORM.source_entity_id == source_entity_id,
                    ExecutionRunProjectionORM.terminal.is_(False),
                    self._scope_filter(owner_scope),
                )
                .order_by(
                    ExecutionRunProjectionORM.updated_at.desc(),
                    ExecutionRunProjectionORM.run_id.desc(),
                )
                .limit(1)
            )

    async def count_active_runs(self, *, owner_scope: OwnerScope) -> int:
        """Non-terminal Runs in one owner scope (admission backpressure, K2-8)."""
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            return int(
                await session.scalar(
                    select(func.count())
                    .select_from(ExecutionRunProjectionORM)
                    .where(
                        ExecutionRunProjectionORM.terminal.is_(False),
                        self._scope_filter(owner_scope),
                    )
                )
                or 0
            )

    async def run_id_for_pending_approval(
        self,
        *,
        approval_id: UUID,
        owner_scope: OwnerScope,
    ) -> UUID | None:
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            return await session.scalar(
                select(ExecutionRunProjectionORM.run_id)
                .where(
                    ExecutionRunProjectionORM.terminal.is_(False),
                    # The pending set: the count column prunes Runs with no
                    # undecided approval before the JSONB containment test.
                    ExecutionRunProjectionORM.pending_approval_count > 0,
                    ExecutionRunProjectionORM.state["pending_approvals"].contains(
                        [{"approval_id": str(approval_id)}]
                    ),
                    self._scope_filter(owner_scope),
                )
                .order_by(ExecutionRunProjectionORM.updated_at.desc())
                .limit(1)
            )

    async def pending_approvals_for_batch(
        self,
        *,
        batch_id: UUID,
        owner_scope: OwnerScope,
    ) -> tuple[ApprovalInboxEntry, ...]:
        """Undecided approvals of one batch, in the batch's declaration order.

        Backed by ``ix_execution_approval_projection_batch``. Batch rows share
        one request event, so order comes from the Run's pending set.
        """
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            rows = (
                await session.scalars(
                    select(ExecutionApprovalProjectionORM).where(
                        ExecutionApprovalProjectionORM.batch_id == batch_id,
                        ExecutionApprovalProjectionORM.status == "pending",
                        self._approval_scope_filter(owner_scope),
                    )
                )
            ).all()
            pending = await self._pending_set(session, rows, owner_scope)
        order = {approval_id: index for index, approval_id in enumerate(pending)}
        ordered = sorted(
            rows,
            key=lambda row: (order.get(row.approval_id, len(order)), str(row.approval_id)),
        )
        digests = {key: value for key, value in pending.items() if value is not None}
        return tuple(self._approval_entry(row, digests) for row in ordered)

    async def pending_approval(
        self,
        *,
        approval_id: UUID,
        owner_scope: OwnerScope,
    ) -> ApprovalInboxEntry | None:
        """One undecided approval in the reviewer's scope, with its frozen policy fields."""
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            row = await session.scalar(
                select(ExecutionApprovalProjectionORM).where(
                    ExecutionApprovalProjectionORM.approval_id == approval_id,
                    ExecutionApprovalProjectionORM.status == "pending",
                    self._approval_scope_filter(owner_scope),
                )
            )
        return self._approval_entry(row, {}) if row is not None else None

    async def execution_policy_revision_id(
        self,
        *,
        run_id: UUID,
        owner_scope: OwnerScope,
    ) -> UUID | None:
        """The execution policy revision the Run froze at admission."""
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            return await session.scalar(
                select(ExecutionRunProjectionORM.execution_policy_revision_id).where(
                    ExecutionRunProjectionORM.run_id == run_id,
                    self._scope_filter(owner_scope),
                )
            )

    async def status_for_run(
        self,
        *,
        run_id: UUID,
        owner_scope: OwnerScope,
    ) -> RunStatus | None:
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            projected = await session.scalar(
                select(ExecutionRunProjectionORM.status).where(
                    ExecutionRunProjectionORM.run_id == run_id,
                    self._scope_filter(owner_scope),
                )
            )
            if projected is not None:
                return RunStatus(projected)
            return None

    async def approval_stats(self, since: datetime) -> dict[str, Any]:
        """Aggregate approval lifecycle data from the formal projection.

        Aggregated in SQL (P2-17): one grouped count plus one AVG over the
        decided rows replaces loading every approval row into memory. Called
        for platform-wide governance overview under a system/admin identity,
        so the aggregate is deliberately global (no tenant filter).
        """
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            status_rows = (
                await session.execute(
                    select(
                        ExecutionApprovalProjectionORM.status,
                        func.count(),
                    )
                    .where(ExecutionApprovalProjectionORM.requested_at >= since)
                    .group_by(ExecutionApprovalProjectionORM.status)
                )
            ).all()
            avg_decision_seconds = await session.scalar(
                select(
                    func.avg(
                        func.extract(
                            "epoch",
                            ExecutionApprovalProjectionORM.decided_at
                            - ExecutionApprovalProjectionORM.requested_at,
                        )
                    )
                ).where(
                    ExecutionApprovalProjectionORM.requested_at >= since,
                    ExecutionApprovalProjectionORM.decided_at.is_not(None),
                )
            )
        outcomes = {"approved": 0, "rejected": 0, "declined": 0, "cancelled": 0}
        pending_count = 0
        for status, count in status_rows:
            if status == "pending":
                pending_count = int(count)
            elif status == "declined_with_feedback":
                # The reviewer refused one call with feedback; the Run continues.
                outcomes["declined"] = int(count)
            elif status in outcomes:
                outcomes[status] = int(count)
        return {
            "pending_count": pending_count,
            "outcomes": outcomes,
            "avg_decision_seconds": (
                float(avg_decision_seconds) if avg_decision_seconds is not None else None
            ),
        }

    async def list_approvals(
        self,
        *,
        owner_scope: OwnerScope,
        status: str | None,
        limit: int,
        offset: int,
        group_by: str | None = None,
    ) -> tuple[ApprovalInboxEntry, ...]:
        """Return a reviewer's scope-filtered approval inbox, newest first.

        Backed by ``ix_execution_approval_projection_{owner,team}_status``.
        ``group_by="root_run"`` (P3-07) orders by each root Run's newest
        request first, so a root's own and its children's approvals are
        contiguous. Delegated children's entries carry the delegation brief.
        """
        from app.infrastructure.execution.postgres_delegations import delegation_briefs

        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            stmt = select(ExecutionApprovalProjectionORM).where(
                self._approval_scope_filter(owner_scope),
                # 澄清不是审批：clarification 是会话内交互（澄清选项卡片），
                # 不进入审批收件箱与待办指示器；治理/合规读取仍可见全量行。
                ExecutionApprovalProjectionORM.approval_kind != "clarification",
            )
            if status is not None:
                stmt = stmt.where(ExecutionApprovalProjectionORM.status == status)
            order = [
                ExecutionApprovalProjectionORM.requested_at.desc(),
                ExecutionApprovalProjectionORM.approval_id.desc(),
            ]
            if group_by == "root_run":
                root = func.coalesce(
                    ExecutionApprovalProjectionORM.root_run_id,
                    ExecutionApprovalProjectionORM.run_id,
                )
                order = [
                    func.max(ExecutionApprovalProjectionORM.requested_at)
                    .over(partition_by=root)
                    .desc(),
                    root.desc(),
                    *order,
                ]
            rows = (
                await session.scalars(
                    stmt.order_by(*order).offset(max(offset, 0)).limit(max(1, min(limit, 200)))
                )
            ).all()
            digests = await self._subject_digests(session, rows, owner_scope)
            briefs = await delegation_briefs(
                session, {row.delegation_id for row in rows if row.delegation_id is not None}
            )
        return tuple(
            replace(
                self._approval_entry(row, digests),
                brief=briefs.get(row.delegation_id) or None,
            )
            for row in rows
        )

    async def _subject_digests(
        self,
        session: AsyncSession,
        rows,
        owner_scope: OwnerScope,
    ) -> dict[UUID, str]:
        """approval_id -> subject digest, from the Runs' recorded approval subjects."""
        run_ids = {row.run_id for row in rows}
        if not run_ids:
            return {}
        subjects = (
            await session.execute(
                select(ExecutionRunProjectionORM.state["approval_subjects"]).where(
                    ExecutionRunProjectionORM.run_id.in_(run_ids),
                    self._scope_filter(owner_scope),
                )
            )
        ).scalars()
        return {
            UUID(str(approval_id)): str(digest)
            for recorded in subjects
            for approval_id, _subject_activity_id, digest in recorded or ()
        }

    async def _pending_set(
        self,
        session: AsyncSession,
        rows,
        owner_scope: OwnerScope,
    ) -> dict[UUID, str | None]:
        """approval_id -> subject digest, in the Runs' ordered pending sets."""
        run_ids = {row.run_id for row in rows}
        if not run_ids:
            return {}
        pending_sets = (
            await session.execute(
                select(ExecutionRunProjectionORM.state["pending_approvals"]).where(
                    ExecutionRunProjectionORM.run_id.in_(run_ids),
                    self._scope_filter(owner_scope),
                )
            )
        ).scalars()
        return {
            UUID(str(item["approval_id"])): item.get("subject_digest")
            for pending in pending_sets
            for item in pending or ()
        }

    @staticmethod
    def _approval_entry(row, digests: dict[UUID, str]) -> ApprovalInboxEntry:
        lineage = (
            {
                "root_run_id": str(row.root_run_id),
                "parent_run_id": str(row.parent_run_id) if row.parent_run_id else None,
                "delegation_id": str(row.delegation_id) if row.delegation_id else None,
            }
            if row.root_run_id is not None
            else None
        )
        return ApprovalInboxEntry(
            approval_id=row.approval_id,
            run_id=row.run_id,
            source_entity_type=row.source_entity_type,
            source_entity_id=row.source_entity_id,
            approval_kind=row.approval_kind,
            subject_activity_id=row.subject_activity_id,
            subject_label=row.subject_label,
            risk_summary=row.risk_summary,
            status=row.status,
            decision=row.decision,
            decided_by_user_id=row.decided_by_user_id,
            requested_at=row.requested_at,
            decided_at=row.decided_at,
            batch_id=row.batch_id,
            invocation_id=row.invocation_id,
            subject_digest=digests.get(row.approval_id),
            lineage=lineage,
            team_id=row.team_id,
            owner_user_id=row.owner_user_id,
            tier=row.tier,
            self_approval_permitted=row.self_approval_permitted,
            quorum_required=row.quorum_required,
            quorum_approvers=tuple(str(voter) for voter in row.quorum_approvers or ()),
            matched_policy_ids=tuple(str(item) for item in row.matched_policy_ids or ()),
            credential_scopes=_credential_scopes(row.credential_scopes),
            preview_status=row.preview_status or "none",
            preview_summary=row.preview_summary
            if row.preview_status in {"ready", "changed"}
            else None,
        )

    async def execution_metrics(
        self,
        *,
        start_at: datetime | None,
        end_at: datetime | None,
    ) -> dict[str, int]:
        """Count formal Run, tool Activity, and approval facts."""
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            run_stmt = select(func.count()).select_from(ExecutionRunProjectionORM)
            tool_stmt = (
                select(func.count())
                .select_from(ExecutionActivityProjectionORM)
                .where(ExecutionActivityProjectionORM.activity_type == activity_types.TOOL_CALL)
            )
            approval_stmt = select(func.count()).select_from(ExecutionApprovalProjectionORM)
            failure_stmt = (
                select(func.count())
                .select_from(ExecutionActivityProjectionORM)
                .where(
                    ExecutionActivityProjectionORM.activity_type == activity_types.TOOL_CALL,
                    ExecutionActivityProjectionORM.status.in_(("failed", "unknown")),
                )
            )
            if start_at is not None:
                run_stmt = run_stmt.where(ExecutionRunProjectionORM.created_at >= start_at)
                tool_stmt = tool_stmt.where(ExecutionActivityProjectionORM.created_at >= start_at)
                approval_stmt = approval_stmt.where(
                    ExecutionApprovalProjectionORM.requested_at >= start_at
                )
                failure_stmt = failure_stmt.where(
                    ExecutionActivityProjectionORM.created_at >= start_at
                )
            if end_at is not None:
                run_stmt = run_stmt.where(ExecutionRunProjectionORM.created_at <= end_at)
                tool_stmt = tool_stmt.where(ExecutionActivityProjectionORM.created_at <= end_at)
                approval_stmt = approval_stmt.where(
                    ExecutionApprovalProjectionORM.requested_at <= end_at
                )
                failure_stmt = failure_stmt.where(
                    ExecutionActivityProjectionORM.created_at <= end_at
                )
            return {
                "run_count": int(await session.scalar(run_stmt) or 0),
                "tool_activity_count": int(await session.scalar(tool_stmt) or 0),
                "approval_request_count": int(await session.scalar(approval_stmt) or 0),
                "tool_activity_failure_count": int(await session.scalar(failure_stmt) or 0),
            }

    async def governance_daily(self, since: datetime) -> list[dict[str, Any]]:
        """Return daily approval requests and failed/unknown tool Activities.

        Aggregated in SQL (P2-17): two ``date_trunc + GROUP BY`` scans replace
        loading every timestamp into memory. Bucketing uses ``date_trunc`` on
        the stored timestamptz, which the old in-memory ``.date()`` bucketing
        matched for UTC-normalized storage (the projector writes UTC). Global
        on purpose — the governance overview is a platform-wide admin view.
        """
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            approval_day = func.date_trunc("day", ExecutionApprovalProjectionORM.requested_at)
            approval_rows = (
                await session.execute(
                    select(approval_day, func.count())
                    .where(ExecutionApprovalProjectionORM.requested_at >= since)
                    .group_by(approval_day)
                )
            ).all()
            failure_day = func.date_trunc("day", ExecutionActivityProjectionORM.terminal_at)
            failure_rows = (
                await session.execute(
                    select(failure_day, func.count())
                    .where(
                        ExecutionActivityProjectionORM.activity_type == activity_types.TOOL_CALL,
                        ExecutionActivityProjectionORM.status.in_(("failed", "unknown")),
                        ExecutionActivityProjectionORM.terminal_at >= since,
                    )
                    .group_by(failure_day)
                )
            ).all()
        daily: dict[str, dict[str, int]] = defaultdict(
            lambda: {"approval_requests": 0, "activity_failures": 0}
        )
        for day, count in approval_rows:
            daily[day.date().isoformat()]["approval_requests"] = int(count)
        for day, count in failure_rows:
            daily[day.date().isoformat()]["activity_failures"] = int(count)
        return [{"date": date, **counts} for date, counts in sorted(daily.items())]

    async def source_governance(
        self,
        *,
        source_entity_type: str,
        source_entity_id: str,
        owner_scope: OwnerScope | None,
    ) -> dict[str, Any]:
        """Read and cryptographically verify formal execution facts."""
        scope_filters = [self._scope_filter(owner_scope)] if owner_scope is not None else []
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            runs = (
                await session.scalars(
                    select(ExecutionRunProjectionORM)
                    .where(
                        ExecutionRunProjectionORM.source_entity_type == source_entity_type,
                        ExecutionRunProjectionORM.source_entity_id == source_entity_id,
                        *scope_filters,
                    )
                    .order_by(
                        ExecutionRunProjectionORM.created_at,
                        ExecutionRunProjectionORM.run_id,
                    )
                )
            ).all()
            run_ids = [run.run_id for run in runs]
            approvals = (
                (
                    await session.scalars(
                        select(ExecutionApprovalProjectionORM)
                        .where(ExecutionApprovalProjectionORM.run_id.in_(run_ids))
                        .order_by(
                            ExecutionApprovalProjectionORM.requested_at,
                            ExecutionApprovalProjectionORM.approval_id,
                        )
                    )
                ).all()
                if run_ids
                else []
            )
            activities = (
                (
                    await session.scalars(
                        select(ExecutionActivityProjectionORM)
                        .where(ExecutionActivityProjectionORM.run_id.in_(run_ids))
                        .order_by(
                            ExecutionActivityProjectionORM.created_at,
                            ExecutionActivityProjectionORM.activity_id,
                        )
                    )
                ).all()
                if run_ids
                else []
            )
            checked_entries = 0
            for run in runs:
                state = RunState.model_validate(run.state)
                snapshot = validated_run_policy_snapshot(state)
                if (
                    state.run_id != run.run_id
                    or state.stream_version != run.stream_version
                    or snapshot.execution_revision_id != run.execution_policy_revision_id
                    or snapshot.execution_policy_digest != run.execution_policy_digest
                    or not hmac.compare_digest(
                        canonical_state_hash(state),
                        run.state_hash,
                    )
                    or len(run.last_event_hash) != 64
                ):
                    raise ValueError("formal Run projection integrity mismatch")
                checked_entries += run.stream_version

        return {
            "chain": {
                "verified": True,
                "checked_runs": len(run_ids),
                "checked_entries": checked_entries,
            },
            "runs": [
                {
                    "run_id": str(run.run_id),
                    "family": run.family,
                    "status": run.status,
                    "execution_policy_revision_id": str(run.execution_policy_revision_id),
                    "execution_policy_digest": run.execution_policy_digest,
                    "created_at": run.created_at.isoformat(),
                    "updated_at": run.updated_at.isoformat(),
                    "terminal_at": run.terminal_at.isoformat()
                    if run.terminal_at is not None
                    else None,
                }
                for run in runs
            ],
            "approvals": [
                {
                    "approval_id": str(item.approval_id),
                    "run_id": str(item.run_id),
                    "approval_kind": item.approval_kind,
                    "subject_activity_id": str(item.subject_activity_id),
                    "subject_label": item.subject_label,
                    "risk_summary": item.risk_summary,
                    "status": item.status,
                    "decision": item.decision,
                    "decided_by_user_id": item.decided_by_user_id,
                    "feedback": item.feedback,
                    "requested_at": item.requested_at.isoformat(),
                    "decided_at": item.decided_at.isoformat()
                    if item.decided_at is not None
                    else None,
                }
                for item in approvals
            ],
            "activities": [
                {
                    "activity_id": str(item.activity_id),
                    "run_id": str(item.run_id),
                    "activity_type": item.activity_type,
                    "status": item.status,
                    "attempt": item.attempt,
                    "failure_code": item.failure_code,
                    "created_at": item.created_at.isoformat(),
                    "terminal_at": item.terminal_at.isoformat()
                    if item.terminal_at is not None
                    else None,
                }
                for item in activities
            ],
        }

    async def list_runs_for_source(
        self,
        *,
        source_entity_type: str,
        source_entity_id: str,
        owner_scope: OwnerScope,
        limit: int,
        offset: int,
    ) -> tuple[RunHistoryEntry, ...]:
        """Return the paged run history for a source entity, newest first."""
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            rows = (
                await session.scalars(
                    select(ExecutionRunProjectionORM)
                    .where(
                        ExecutionRunProjectionORM.source_entity_type == source_entity_type,
                        ExecutionRunProjectionORM.source_entity_id == source_entity_id,
                        self._scope_filter(owner_scope),
                    )
                    .order_by(
                        ExecutionRunProjectionORM.created_at.desc(),
                        ExecutionRunProjectionORM.run_id.desc(),
                    )
                    .offset(max(offset, 0))
                    .limit(max(1, min(limit, 500)))
                )
            ).all()
        return tuple(
            RunHistoryEntry(
                run_id=row.run_id,
                family=row.family,
                status=RunStatus(row.status),
                created_at=row.created_at,
                updated_at=row.updated_at,
                terminal_at=row.terminal_at,
                failure_code=(row.state or {}).get("failure_code"),
            )
            for row in rows
        )

    async def resource_build(
        self,
        *,
        build_id: str,
        owner_scope: OwnerScope,
    ) -> ResourceBuildView | None:
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            record = await session.scalar(
                select(ExecutionResourceBuildProjectionORM).where(
                    ExecutionResourceBuildProjectionORM.build_id == build_id,
                    self._resource_scope_filter(owner_scope),
                )
            )
        return self._resource_build_view(record)

    async def active_resource_build(
        self,
        *,
        resource_kind: str,
        resource_id: str,
        owner_scope: OwnerScope,
    ) -> ResourceBuildView | None:
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            record = await session.scalar(
                select(ExecutionResourceBuildProjectionORM)
                .where(
                    ExecutionResourceBuildProjectionORM.resource_kind == resource_kind,
                    ExecutionResourceBuildProjectionORM.resource_id == resource_id,
                    ExecutionResourceBuildProjectionORM.status.not_in(
                        (
                            RunStatus.COMPLETED.value,
                            RunStatus.FAILED.value,
                            RunStatus.CANCELLED.value,
                        )
                    ),
                    self._resource_scope_filter(owner_scope),
                )
                .order_by(
                    ExecutionResourceBuildProjectionORM.updated_at.desc(),
                    ExecutionResourceBuildProjectionORM.run_id.desc(),
                )
                .limit(1)
            )
        return self._resource_build_view(record)

    @staticmethod
    def _resource_build_view(record) -> ResourceBuildView | None:
        if record is None or record.candidate_version_id is None:
            return None
        return ResourceBuildView(
            build_id=record.build_id,
            run_id=record.run_id,
            resource_kind=record.resource_kind,
            resource_id=record.resource_id,
            status=RunStatus(record.status),
            phase=record.phase,
            progress=record.progress,
            active_version_id=record.active_version_id,
            candidate_version_id=record.candidate_version_id,
            failure_code=record.failure_code,
            created_at=record.created_at,
            updated_at=record.updated_at,
            terminal_at=record.terminal_at,
        )

    @staticmethod
    def _scope_filter(owner_scope: OwnerScope):
        if owner_scope.type == OwnerScopeType.PERSONAL:
            return ExecutionRunProjectionORM.owner_user_id == owner_scope.user_id
        if owner_scope.type == OwnerScopeType.TEAM and owner_scope.team_id:
            return ExecutionRunProjectionORM.team_id == owner_scope.team_id
        raise ValueError("team scope requires team_id")

    @staticmethod
    def _resource_scope_filter(owner_scope: OwnerScope):
        if owner_scope.type == OwnerScopeType.PERSONAL:
            return ExecutionResourceBuildProjectionORM.owner_user_id == owner_scope.user_id
        if owner_scope.type == OwnerScopeType.TEAM and owner_scope.team_id:
            return ExecutionResourceBuildProjectionORM.team_id == owner_scope.team_id
        raise ValueError("team scope requires team_id")

    @staticmethod
    def _approval_scope_filter(owner_scope: OwnerScope):
        if owner_scope.type == OwnerScopeType.PERSONAL:
            return ExecutionApprovalProjectionORM.owner_user_id == owner_scope.user_id
        if owner_scope.type == OwnerScopeType.TEAM and owner_scope.team_id:
            return ExecutionApprovalProjectionORM.team_id == owner_scope.team_id
        raise ValueError("team scope requires team_id")


__all__ = ["PostgresRunProjection"]


def _credential_scopes(stored: object) -> tuple[ApprovalCredentialScope, ...]:
    """Projected credential scopes, re-read as names only.

    Anything but an ``{integration_name, scope}`` pair of strings is dropped,
    and no other key is ever carried, so the inbox cannot surface a value.
    """
    if not isinstance(stored, list):
        return ()
    return tuple(
        ApprovalCredentialScope(integration_name=item["integration_name"], scope=item["scope"])
        for item in stored
        if isinstance(item, dict)
        and isinstance(item.get("integration_name"), str)
        and isinstance(item.get("scope"), str)
    )
