"""Resolve a Run's trace root by following ``parent_run_id`` (bounded)."""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.models.authorization import AuthorizationContext
from app.infrastructure.execution.models import ExecutionRunProjectionORM
from app.infrastructure.security.db_authorization import configure_session_authorization

logger = logging.getLogger(__name__)

MAX_ROOT_DEPTH = 16
_CACHE_SIZE = 4096


async def follow_parent_chain(
    run_id: UUID,
    parent: UUID | None,
    *,
    parent_of: Callable[[UUID], Awaitable[UUID | None]],
    known_root: Callable[[UUID], UUID | None] = lambda _run: None,
) -> UUID:
    """Walk ``parent_run_id`` up to the trace root (at most 16 hops).

    ``known_root`` short-circuits at an ancestor whose root is already known;
    an ancestor ``parent_of`` cannot find is still the best-known root.
    """
    start = run_id
    for _ in range(MAX_ROOT_DEPTH):
        if parent is None:
            return run_id
        root = known_root(parent)
        if root is not None:
            return root
        run_id, parent = parent, await parent_of(parent)
    if parent is not None:
        logger.warning("Run %s parent chain exceeds %d hops", start, MAX_ROOT_DEPTH)
    return run_id


async def projected_parent(session: AsyncSession, run_id: UUID) -> UUID | None:
    return await session.scalar(
        select(ExecutionRunProjectionORM.parent_run_id).where(
            ExecutionRunProjectionORM.run_id == run_id
        )
    )


class PostgresRootRunResolver:
    """``RootRunResolver`` over the Run projection; a Run's root never changes."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        authorization: AuthorizationContext,
    ) -> None:
        self._session_factory = session_factory
        self._authorization = authorization
        self._roots: OrderedDict[UUID, UUID] = OrderedDict()

    async def resolve(self, run_id: UUID) -> UUID:
        cached = self._roots.get(run_id)
        if cached is not None:
            self._roots.move_to_end(run_id)
            return cached
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            own = (
                await session.execute(
                    select(ExecutionRunProjectionORM.parent_run_id).where(
                        ExecutionRunProjectionORM.run_id == run_id
                    )
                )
            ).one_or_none()
            if own is None:
                # Not projected yet: the Run itself is the best-known root, but
                # must not be remembered as such.
                return run_id
            root = await follow_parent_chain(
                run_id,
                own.parent_run_id,
                parent_of=lambda parent: projected_parent(session, parent),
                known_root=self._roots.get,
            )
        self._roots[run_id] = root
        if len(self._roots) > _CACHE_SIZE:
            self._roots.popitem(last=False)
        return root


__all__ = ["MAX_ROOT_DEPTH", "PostgresRootRunResolver", "follow_parent_chain", "projected_parent"]
