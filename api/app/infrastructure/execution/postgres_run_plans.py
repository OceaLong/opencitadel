"""``execution_run_plans``: content-addressed ``RunPlan`` versions (P3-08).

The plan tools (kernel role) store every version they produce before the
result returns; the row is keyed by the version's digest, so a repeated put
(a retried call producing the same version) is a no-op, and ``activity_id``
names the call that stored it first (a re-run of that call reads it back). Rows are immutable
and never rebuilt from events: ``PlanVersionProduced`` only names the digest.
Reads verify the digest again (``RunPlan`` validation). Tenant RLS as an
execution root table (0065run_plans).
"""

from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.execution.run_plan import RunPlan
from app.domain.models.scope import OwnerScope
from app.infrastructure.execution.models import (
    ExecutionActivityProjectionORM,
    ExecutionRunPlanORM,
    ExecutionRunProjectionORM,
)

# The plan view lists at most this many recorded versions (the newest).
PLAN_HISTORY_LIMIT = 50


def _owner(scope: OwnerScope) -> dict[str, str | None]:
    if scope.team_id:
        return {"owner_user_id": None, "team_id": scope.team_id}
    return {"owner_user_id": scope.user_id, "team_id": None}


def _scoped(scope: OwnerScope, run_id: UUID):
    owner = _owner(scope)
    return (
        ExecutionRunPlanORM.run_id == run_id,
        ExecutionRunPlanORM.owner_user_id.is_(None)
        if owner["owner_user_id"] is None
        else ExecutionRunPlanORM.owner_user_id == owner["owner_user_id"],
        ExecutionRunPlanORM.team_id.is_(None)
        if owner["team_id"] is None
        else ExecutionRunPlanORM.team_id == owner["team_id"],
    )


async def put_plan(
    session: AsyncSession, scope: OwnerScope, run_id: UUID, plan: RunPlan, *, activity_id: UUID
) -> None:
    await session.execute(
        pg_insert(ExecutionRunPlanORM)
        .values(
            digest=plan.digest,
            run_id=run_id,
            plan_id=plan.plan_id,
            version=plan.version,
            created_from_round=plan.created_from_round,
            activity_id=activity_id,
            body=plan.model_dump(mode="json"),
            **_owner(scope),
        )
        .on_conflict_do_nothing(index_elements=["digest"])
    )
    stored = await get_plan(session, scope, run_id, plan.digest)
    if stored != plan:
        # The digest is taken by another Run's (or scope's) row.
        raise ValueError("PLAN_DIGEST_CONFLICT")


async def get_plan(
    session: AsyncSession, scope: OwnerScope, run_id: UUID, digest: str
) -> RunPlan | None:
    body = await session.scalar(
        select(ExecutionRunPlanORM.body).where(
            ExecutionRunPlanORM.digest == digest, *_scoped(scope, run_id)
        )
    )
    return RunPlan.model_validate(body) if body is not None else None


async def plan_for_activity(
    session: AsyncSession, scope: OwnerScope, run_id: UUID, activity_id: UUID
) -> RunPlan | None:
    """The version this plan call (Activity) stored first, if any."""
    body = await session.scalar(
        select(ExecutionRunPlanORM.body)
        .where(ExecutionRunPlanORM.activity_id == activity_id, *_scoped(scope, run_id))
        .order_by(ExecutionRunPlanORM.created_at, ExecutionRunPlanORM.digest)
        .limit(1)
    )
    return RunPlan.model_validate(body) if body is not None else None


async def head_plan(session: AsyncSession, scope: OwnerScope, run_id: UUID) -> RunPlan | None:
    """The highest stored version (recorded or not); ties: the newest row."""
    body = await session.scalar(
        select(ExecutionRunPlanORM.body)
        .where(*_scoped(scope, run_id))
        .order_by(
            ExecutionRunPlanORM.version.desc(),
            ExecutionRunPlanORM.created_at.desc(),
            ExecutionRunPlanORM.digest,
        )
        .limit(1)
    )
    return RunPlan.model_validate(body) if body is not None else None


async def read_run_plan(session: AsyncSession, run_id: UUID) -> dict:
    """The plan view of one Run (API role, tenant RLS), from formal projections.

    ``head``: ``RunState.plan_head`` in the Run projection (``PlanVersionProduced``).
    ``versions``: the recorded versions, oldest first -- each version up to the
    head stored by a plan call whose Activity succeeded (``PlanVersionProduced``
    requires a succeeded call and records versions 1..head in order; a version
    stored by a call that then failed was never recorded). The newest
    ``PLAN_HISTORY_LIMIT`` only; ``truncated`` counts the older ones.
    """
    head = await session.scalar(
        select(ExecutionRunProjectionORM.state["plan_head"]).where(
            ExecutionRunProjectionORM.run_id == run_id
        )
    )
    if not isinstance(head, dict) or not isinstance(head.get("version"), int):
        return {"head": None, "versions": [], "truncated": 0}
    newest = head["version"]
    succeeded = select(ExecutionActivityProjectionORM.activity_id).where(
        ExecutionActivityProjectionORM.run_id == run_id,
        ExecutionActivityProjectionORM.status == "succeeded",
    )
    rows = (
        await session.execute(
            select(
                ExecutionRunPlanORM.digest,
                ExecutionRunPlanORM.version,
                ExecutionRunPlanORM.created_from_round,
                ExecutionRunPlanORM.created_at,
                ExecutionRunPlanORM.body,
            )
            .where(
                ExecutionRunPlanORM.run_id == run_id,
                ExecutionRunPlanORM.version <= newest,
                ExecutionRunPlanORM.version > newest - PLAN_HISTORY_LIMIT,
                ExecutionRunPlanORM.activity_id.in_(succeeded),
            )
            .order_by(
                ExecutionRunPlanORM.version,
                ExecutionRunPlanORM.created_at,
                ExecutionRunPlanORM.digest,
            )
        )
    ).all()
    by_version: dict[int, dict] = {}
    for row in rows:
        value = {
            "digest": row.digest,
            "version": row.version,
            "created_from_round": row.created_from_round,
            "recorded_at": row.created_at,
            "body": row.body,
        }
        # The head version is the recorded digest; otherwise the first stored.
        if row.version not in by_version or row.digest == head.get("digest"):
            by_version[row.version] = value
    return {
        "head": head,
        "versions": [by_version[version] for version in sorted(by_version)],
        "truncated": max(0, newest - PLAN_HISTORY_LIMIT),
    }


class PostgresRunPlanStore:
    """``RunPlanStore`` over the unit of work's session (one transaction per call)."""

    def __init__(self, uow_factory: Callable) -> None:
        self._uow_factory = uow_factory

    async def put(
        self, scope: OwnerScope, run_id: UUID, plan: RunPlan, *, activity_id: UUID
    ) -> None:
        async with self._uow_factory() as uow:
            await put_plan(uow.db_session, scope, run_id, plan, activity_id=activity_id)
            await uow.commit()

    async def for_activity(
        self, scope: OwnerScope, run_id: UUID, activity_id: UUID
    ) -> RunPlan | None:
        async with self._uow_factory() as uow:
            return await plan_for_activity(uow.db_session, scope, run_id, activity_id)

    async def get(self, scope: OwnerScope, run_id: UUID, digest: str) -> RunPlan | None:
        async with self._uow_factory() as uow:
            return await get_plan(uow.db_session, scope, run_id, digest)

    async def head(self, scope: OwnerScope, run_id: UUID) -> RunPlan | None:
        async with self._uow_factory() as uow:
            return await head_plan(uow.db_session, scope, run_id)


__all__ = [
    "PLAN_HISTORY_LIMIT",
    "PostgresRunPlanStore",
    "get_plan",
    "head_plan",
    "plan_for_activity",
    "put_plan",
    "read_run_plan",
]
