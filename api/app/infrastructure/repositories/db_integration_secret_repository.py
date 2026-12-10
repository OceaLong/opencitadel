"""PostgreSQL store for ``integration_secrets`` (one session / transaction).

Row visibility follows the session's authorization context (tenant RLS);
rotation and the resolution of global secrets need a system scope.
"""

from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services.integration_secret_service import StoredSecret
from app.infrastructure.models.integration_secret import (
    IntegrationSecretKekORM,
    IntegrationSecretORM,
)


def _to_stored(row: IntegrationSecretORM) -> StoredSecret:
    return StoredSecret(
        id=row.id,
        owner_user_id=row.owner_user_id,
        team_id=row.team_id,
        kind=row.kind,
        label=row.label,
        ciphertext=bytes(row.ciphertext),
        kek_id=row.kek_id,
    )


class DBIntegrationSecretRepository:
    def __init__(
        self,
        db_session: AsyncSession,
        *,
        commit: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.db_session = db_session
        # Inside a UoW the UoW owns the transaction lifecycle.
        self._commit = commit

    async def insert(self, secret: StoredSecret) -> None:
        self.db_session.add(
            IntegrationSecretORM(
                id=secret.id,
                owner_user_id=secret.owner_user_id,
                team_id=secret.team_id,
                kind=secret.kind,
                label=secret.label,
                ciphertext=secret.ciphertext,
                kek_id=secret.kek_id,
            )
        )
        await self.db_session.flush()

    async def get(self, secret_id: UUID) -> StoredSecret | None:
        row = await self.db_session.get(IntegrationSecretORM, secret_id)
        return _to_stored(row) if row is not None else None

    async def list_for_rotation(
        self,
        *,
        current_kek_id: str,
        readable_kek_ids: frozenset[str],
        after: UUID | None,
        limit: int,
    ) -> list[StoredSecret]:
        if not readable_kek_ids:
            return []
        conditions = [
            IntegrationSecretORM.kek_id != current_kek_id,
            IntegrationSecretORM.kek_id.in_(sorted(readable_kek_ids)),
        ]
        if after is not None:
            conditions.append(IntegrationSecretORM.id > after)
        result = await self.db_session.execute(
            select(IntegrationSecretORM)
            .where(*conditions)
            .order_by(IntegrationSecretORM.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return [_to_stored(row) for row in result.scalars().all()]

    async def get_check_value(self, kek_id: str) -> bytes | None:
        value = await self.db_session.scalar(
            select(IntegrationSecretKekORM.check_value).where(
                IntegrationSecretKekORM.kek_id == kek_id
            )
        )
        return bytes(value) if value is not None else None

    async def add_check_value(self, kek_id: str, check_value: bytes) -> None:
        await self.db_session.execute(
            pg_insert(IntegrationSecretKekORM)
            .values(kek_id=kek_id, check_value=check_value)
            .on_conflict_do_nothing(index_elements=["kek_id"])
        )

    async def count_unreadable(self, *, readable_kek_ids: frozenset[str]) -> int:
        return int(
            await self.db_session.scalar(
                select(func.count())
                .select_from(IntegrationSecretORM)
                .where(IntegrationSecretORM.kek_id.not_in(sorted(readable_kek_ids)))
            )
            or 0
        )

    async def count_by_kek_id(self) -> dict[str, int]:
        rows = await self.db_session.execute(
            select(IntegrationSecretORM.kek_id, func.count()).group_by(IntegrationSecretORM.kek_id)
        )
        return {kek_id: int(count) for kek_id, count in rows.all()}

    async def replace_ciphertext(
        self, secret_id: UUID, *, expected_kek_id: str, ciphertext: bytes, kek_id: str
    ) -> bool:
        result = await self.db_session.execute(
            update(IntegrationSecretORM)
            .where(
                IntegrationSecretORM.id == secret_id,
                IntegrationSecretORM.kek_id == expected_kek_id,
            )
            .values(ciphertext=ciphertext, kek_id=kek_id, rotated_at=func.now())
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    async def commit(self) -> None:
        if self._commit is not None:
            await self._commit()
        else:
            await self.db_session.commit()
