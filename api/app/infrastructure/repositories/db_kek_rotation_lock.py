"""Cluster-wide KEK rotation lock (PostgreSQL session-level advisory lock).

``hold`` checks out one connection in autocommit mode (so it never sits
"idle in transaction" and ``idle_in_transaction_session_timeout`` cannot end
it mid-rotation), takes ``pg_try_advisory_lock`` and keeps the connection for
the whole rotation, then releases the lock explicitly. If the release fails,
the connection is invalidated (closed) instead of going back to the pool, so
the lock can never outlive the rotation on a pooled connection; a crashed or
killed holder's connection drops and PostgreSQL releases the lock. The
rotation's own work runs in other sessions.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_LOCK_KEY = "opencitadel:kek-rotation"
_TRY_LOCK = text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))")
_UNLOCK = text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))")
_AUTOCOMMIT = {"isolation_level": "AUTOCOMMIT"}


class PostgresKekRotationLock:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[bool]:
        async with self._session_factory() as session:
            connection = await session.connection(execution_options=_AUTOCOMMIT)
            acquired = bool(await connection.scalar(_TRY_LOCK, {"key": _LOCK_KEY}))
            try:
                yield acquired
            finally:
                if acquired:
                    await _release(connection)

    async def held_elsewhere(self) -> bool:
        async with self._session_factory() as session:
            connection = await session.connection(execution_options=_AUTOCOMMIT)
            if not await connection.scalar(_TRY_LOCK, {"key": _LOCK_KEY}):
                return True
            await _release(connection)
            return False


async def _release(connection) -> None:
    try:
        released = bool(await connection.scalar(_UNLOCK, {"key": _LOCK_KEY}))
    except BaseException:
        await connection.invalidate()
        raise
    if not released:
        await connection.invalidate()
