from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime

from sqlalchemy import exists, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models.service_api_key import ServiceApiKey
from app.domain.repositories.service_api_key_repository import ServiceApiKeyRepository
from app.infrastructure.models.service_api_key import (
    ServiceApiKeyORM,
    ServiceApiKeyScopeORM,
    ServiceApiKeyTaskORM,
)


class DBServiceApiKeyRepository(ServiceApiKeyRepository):
    def __init__(self, db_session: AsyncSession) -> None:
        self.db_session = db_session

    async def _scopes(self, key_ids: Iterable[str]) -> dict[str, tuple[str, ...]]:
        ids = list(key_ids)
        if not ids:
            return {}
        result = await self.db_session.execute(
            select(ServiceApiKeyScopeORM.key_id, ServiceApiKeyScopeORM.scope)
            .where(ServiceApiKeyScopeORM.key_id.in_(ids))
            .order_by(ServiceApiKeyScopeORM.key_id, ServiceApiKeyScopeORM.scope)
        )
        found: dict[str, list[str]] = defaultdict(list)
        for key_id, scope in result.all():
            found[key_id].append(scope)
        return {key_id: tuple(scopes) for key_id, scopes in found.items()}

    async def _with_scopes(self, record: ServiceApiKeyORM) -> ServiceApiKey:
        scopes = await self._scopes([record.id])
        return record.to_domain(scopes.get(record.id, ()))

    async def get_by_hash(self, key_hash: str) -> ServiceApiKey | None:
        result = await self.db_session.execute(
            select(ServiceApiKeyORM).where(
                ServiceApiKeyORM.key_hash == key_hash,
                ServiceApiKeyORM.revoked_at.is_(None),
                or_(
                    ServiceApiKeyORM.expires_at.is_(None),
                    ServiceApiKeyORM.expires_at > datetime.now(UTC),
                ),
            )
        )
        record = result.scalar_one_or_none()
        return await self._with_scopes(record) if record else None

    async def list_for_user(self, user_id: str) -> list[ServiceApiKey]:
        result = await self.db_session.execute(
            select(ServiceApiKeyORM)
            .where(ServiceApiKeyORM.owner_user_id == user_id)
            .order_by(ServiceApiKeyORM.created_at.desc())
        )
        records = result.scalars().all()
        scopes = await self._scopes(record.id for record in records)
        return [record.to_domain(scopes.get(record.id, ())) for record in records]

    async def save(self, key: ServiceApiKey) -> None:
        """Insert a new key with its scopes, or update an existing key's mutable fields.

        Scopes, team binding and the legacy marker are fixed at creation.
        """
        record = await self.db_session.get(ServiceApiKeyORM, key.id)
        if record:
            record.update_from_domain(key)
            return
        self.db_session.add(ServiceApiKeyORM.from_domain(key))
        if key.scopes:
            # The parent row must exist before its scope rows (FK, no relationship).
            await self.db_session.flush()
            self.db_session.add_all(
                ServiceApiKeyScopeORM(key_id=key.id, scope=scope) for scope in key.scopes
            )

    async def rotate(
        self, key_id: str, user_id: str, *, key_hash: str, prefix: str
    ) -> ServiceApiKey | None:
        """换发密钥材料：仅命中属主本人的未撤销 Key；返回更新后的 Key。"""
        record = await self.db_session.get(ServiceApiKeyORM, key_id)
        if record is None or record.owner_user_id != user_id or record.revoked_at is not None:
            return None
        record.key_hash = key_hash
        record.prefix = prefix
        record.last_used_at = None
        return await self._with_scopes(record)

    async def record_task(self, key_id: str, session_id: str) -> None:
        await self.db_session.execute(
            pg_insert(ServiceApiKeyTaskORM)
            .values(key_id=key_id, session_id=session_id)
            .on_conflict_do_nothing()
        )

    async def started_task(self, key_id: str, session_id: str) -> bool:
        return bool(
            await self.db_session.scalar(
                select(
                    exists().where(
                        ServiceApiKeyTaskORM.key_id == key_id,
                        ServiceApiKeyTaskORM.session_id == session_id,
                    )
                )
            )
        )

    async def lock_active_for_decision(self, key_id: str) -> ServiceApiKey | None:
        result = await self.db_session.execute(
            select(ServiceApiKeyORM)
            .where(
                ServiceApiKeyORM.id == key_id,
                ServiceApiKeyORM.revoked_at.is_(None),
                or_(
                    ServiceApiKeyORM.expires_at.is_(None),
                    ServiceApiKeyORM.expires_at > datetime.now(UTC),
                ),
            )
            .with_for_update(read=True)
        )
        record = result.scalar_one_or_none()
        return await self._with_scopes(record) if record else None

    async def revoke(self, key_id: str, user_id: str) -> None:
        await self.db_session.execute(
            update(ServiceApiKeyORM)
            .where(
                ServiceApiKeyORM.id == key_id,
                ServiceApiKeyORM.owner_user_id == user_id,
                ServiceApiKeyORM.revoked_at.is_(None),
            )
            .values(revoked_at=datetime.now(UTC))
        )
