"""Approval-decision audit outbox (Phase 4, P4-A08).

``PostgresApprovalAuditOutbox`` is the decision unit of work's writer: the
audit entry goes into ``execution_approval_audit_outbox`` in the same
transaction as the decision command and the approver lock, so either all of
them commit or none does.

``PostgresApprovalAuditDelivery`` is the kernel's deliverer: each pending row
becomes one ``audit_logs`` chain entry whose id is the row's ``outbox_id``,
and the row is marked delivered in that same transaction. A redelivery
therefore never adds a second audit row.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.models.audit_log import AuditLog
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import OwnerScope, OwnerScopeType
from app.infrastructure.execution.models import ExecutionApprovalAuditOutboxORM
from app.infrastructure.models.audit_log import AuditLogORM
from app.infrastructure.observability.execution_metrics import (
    EXECUTION_APPROVAL_AUDIT_PARKED_ROWS,
)
from app.infrastructure.repositories.db_audit_repository import DBAuditRepository
from app.infrastructure.security.db_authorization import configure_session_authorization

logger = logging.getLogger(__name__)

# Failed deliveries back off exponentially; after MAX_DELIVERY_ATTEMPTS a row
# is parked (kept, flagged, logged at error level) instead of retried forever.
BASE_RETRY_DELAY = timedelta(seconds=1)
MAX_RETRY_DELAY = timedelta(minutes=5)
MAX_DELIVERY_ATTEMPTS = 10
# Rows one pass may try, as a multiple of its ``limit``.
SCAN_FACTOR = 4

_PAYLOAD_FIELDS = ("actor_user_id", "actor_ip", "action", "resource_type", "resource_id", "team_id")


def approval_audit_outbox_id(dedupe_key: str) -> UUID:
    """Stable row (and audit) id of one decision command's audit entry."""
    return uuid5(NAMESPACE_URL, f"opencitadel:approval-audit:{dedupe_key}")


class PostgresApprovalAuditOutbox:
    """Writes the audit entry inside the caller's (decision) transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def append(
        self, *, dedupe_key: str, run_id: UUID, owner_scope: OwnerScope, log: AuditLog
    ) -> bool:
        team = owner_scope.type == OwnerScopeType.TEAM and owner_scope.team_id is not None
        payload: dict[str, Any] = {field: getattr(log, field) for field in _PAYLOAD_FIELDS}
        payload["metadata"] = log.metadata
        inserted = await self._session.scalar(
            pg_insert(ExecutionApprovalAuditOutboxORM)
            .values(
                outbox_id=approval_audit_outbox_id(dedupe_key),
                dedupe_key=dedupe_key,
                run_id=run_id,
                payload=payload,
                owner_user_id=None if team else owner_scope.user_id,
                team_id=owner_scope.team_id if team else None,
                created_at=log.created_at,
            )
            .on_conflict_do_nothing(index_elements=["dedupe_key"])
            .returning(ExecutionApprovalAuditOutboxORM.outbox_id)
        )
        return inserted is not None


class PostgresApprovalAuditDelivery:
    """Delivers pending approval audit entries into the audit chain (kernel)."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        authorization: AuthorizationContext,
        signing_key: str,
        signing_key_id: str,
    ) -> None:
        self._sessions = session_factory
        self._authorization = authorization
        self._signing_key = signing_key
        self._signing_key_id = signing_key_id

    async def deliver_pending(self, *, limit: int, now: datetime) -> int:
        """Deliver up to ``limit`` due entries; failing rows never block the rest.

        A failed row is pushed back (``next_attempt_at``, exponential backoff)
        and therefore not offered again in this pass, so the scan moves on to
        the rows behind it. After ``MAX_DELIVERY_ATTEMPTS`` a row is parked:
        kept undelivered with ``parked_at`` set and an error log for alerting,
        and no longer offered. The pass touches at most
        ``limit * SCAN_FACTOR`` rows.
        """
        if limit <= 0:
            raise ValueError("limit must be positive")
        delivered = scanned = 0
        budget = limit * SCAN_FACTOR
        while delivered < limit and scanned < budget:
            pending = await self._due(now=now, limit=min(limit - delivered, budget - scanned))
            if not pending:
                break
            for outbox_id in pending:
                scanned += 1
                delivered += int(await self._deliver_one(outbox_id, now=now))
        await self._refresh_parked_gauge()
        return delivered

    async def _refresh_parked_gauge(self) -> None:
        """Publish how many audit entries are parked (alerting beyond one log line)."""
        try:
            async with self._sessions() as session:
                await configure_session_authorization(session, self._authorization)
                parked = await session.scalar(
                    select(func.count())
                    .select_from(ExecutionApprovalAuditOutboxORM)
                    .where(
                        ExecutionApprovalAuditOutboxORM.delivered_at.is_(None),
                        ExecutionApprovalAuditOutboxORM.parked_at.is_not(None),
                    )
                )
        except Exception as error:  # noqa: BLE001 - a metric read never fails delivery
            logger.warning("审批审计搁置计数读取失败 error=%s", type(error).__name__)
            return
        EXECUTION_APPROVAL_AUDIT_PARKED_ROWS.set(int(parked or 0))

    async def _due(self, *, now: datetime, limit: int) -> list[UUID]:
        row = ExecutionApprovalAuditOutboxORM
        async with self._sessions() as session:
            await configure_session_authorization(session, self._authorization)
            return list(
                (
                    await session.scalars(
                        select(row.outbox_id)
                        .where(
                            row.delivered_at.is_(None),
                            row.parked_at.is_(None),
                            or_(row.next_attempt_at.is_(None), row.next_attempt_at <= now),
                        )
                        .order_by(row.created_at, row.outbox_id)
                        .limit(limit)
                    )
                ).all()
            )

    async def _deliver_one(self, outbox_id: UUID, *, now: datetime) -> bool:
        """One row per transaction: a poison row never holds back the others."""
        try:
            async with self._sessions() as session:
                await configure_session_authorization(session, self._authorization)
                row = await session.scalar(
                    select(ExecutionApprovalAuditOutboxORM)
                    .where(
                        ExecutionApprovalAuditOutboxORM.outbox_id == outbox_id,
                        ExecutionApprovalAuditOutboxORM.delivered_at.is_(None),
                        ExecutionApprovalAuditOutboxORM.parked_at.is_(None),
                    )
                    .with_for_update(skip_locked=True)
                )
                if row is None:
                    # Delivered or parked meanwhile, or another worker holds it.
                    return False
                already = await session.scalar(
                    select(AuditLogORM.id).where(AuditLogORM.id == str(row.outbox_id))
                )
                if already is None:
                    payload = row.payload
                    await DBAuditRepository(
                        session,
                        signing_key=self._signing_key,
                        signing_key_id=self._signing_key_id,
                    ).add(
                        AuditLog(
                            id=str(row.outbox_id),
                            actor_user_id=payload.get("actor_user_id"),
                            actor_ip=str(payload.get("actor_ip") or ""),
                            action=str(payload["action"]),
                            resource_type=str(payload.get("resource_type") or ""),
                            resource_id=str(payload.get("resource_id") or ""),
                            team_id=payload.get("team_id"),
                            metadata=dict(payload.get("metadata") or {}),
                            created_at=row.created_at,
                        )
                    )
                row.delivered_at = now
                await session.commit()
                return True
        except Exception as error:  # noqa: BLE001 - every row failure backs off, never blocks
            # Cancellation (BaseException) propagates. Ids and the error class
            # only: the payload stays in the row.
            logger.warning("审批审计投递失败 outbox=%s error=%s", outbox_id, type(error).__name__)
            await self._record_failure(outbox_id, type(error).__name__, now=now)
            return False

    async def _record_failure(self, outbox_id: UUID, error: str, *, now: datetime) -> None:
        """Back the row off; park it once it reached ``MAX_DELIVERY_ATTEMPTS``."""
        try:
            async with self._sessions() as session:
                await configure_session_authorization(session, self._authorization)
                attempts = await session.scalar(
                    select(ExecutionApprovalAuditOutboxORM.attempts)
                    .where(ExecutionApprovalAuditOutboxORM.outbox_id == outbox_id)
                    .with_for_update()
                )
                if attempts is None:
                    return
                attempts += 1
                parked = attempts >= MAX_DELIVERY_ATTEMPTS
                await session.execute(
                    update(ExecutionApprovalAuditOutboxORM)
                    .where(ExecutionApprovalAuditOutboxORM.outbox_id == outbox_id)
                    .values(
                        attempts=attempts,
                        last_error=error[:128],
                        next_attempt_at=now + retry_delay(attempts),
                        parked_at=now if parked else None,
                    )
                )
                await session.commit()
            if parked:
                # Alert hook: a parked row is an audit entry that needs an operator.
                logger.error(
                    "审批审计投递已搁置，需人工处理 outbox=%s attempts=%d error=%s",
                    outbox_id,
                    attempts,
                    error,
                )
        except Exception as error:  # noqa: BLE001 - move on; the scan budget bounds the pass
            logger.warning(
                "审批审计投递失败计数写入失败 outbox=%s error=%s", outbox_id, type(error).__name__
            )


def retry_delay(attempts: int) -> timedelta:
    """Exponential backoff after the ``attempts``-th failure, capped."""
    return min(BASE_RETRY_DELAY * (2 ** max(attempts - 1, 0)), MAX_RETRY_DELAY)


__all__ = [
    "MAX_DELIVERY_ATTEMPTS",
    "PostgresApprovalAuditDelivery",
    "PostgresApprovalAuditOutbox",
    "approval_audit_outbox_id",
    "retry_delay",
]
