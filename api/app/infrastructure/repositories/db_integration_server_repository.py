from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models.integration_server import A2AServerRecord, MCPServerRecord
from app.domain.models.scope import OwnerScope, OwnerScopeType
from app.domain.models.secret_ref import is_secret_ref, secret_id_from_ref
from app.domain.repositories.integration_server_repository import (
    A2AServerRepository,
    MCPServerRepository,
)
from app.infrastructure.models.integration_secret import IntegrationSecretORM
from app.infrastructure.models.integration_server import A2AServerORM, MCPServerORM
from app.infrastructure.security.api_key_cipher import ApiKeyCipher
from app.infrastructure.security.secret_dict_cipher import decrypt_secret_dict, decrypt_url


def _secret_ids(record: MCPServerRecord | None) -> set[UUID]:
    """``integration_secrets`` rows a record references (url/headers/env)."""
    if record is None:
        return set()
    values = [record.url, *(record.headers or {}).values(), *(record.env or {}).values()]
    return {secret_id_from_ref(value) for value in values if is_secret_ref(value)}


class DBMCPServerRepository(MCPServerRepository):
    def __init__(self, db_session: AsyncSession, cipher: ApiKeyCipher) -> None:
        self.db_session = db_session
        self.cipher = cipher

    def _apply_scope(self, stmt, scope: OwnerScope | None):
        """scope=None means global-only, unlike inference resource repositories."""
        if scope is None:
            return stmt.where(MCPServerORM.visibility == "global")
        if scope.type == OwnerScopeType.TEAM:
            owner_filter = MCPServerORM.team_id == scope.team_id
        else:
            owner_filter = (MCPServerORM.owner_user_id == scope.user_id) & MCPServerORM.team_id.is_(
                None
            )
        return stmt.where(or_(MCPServerORM.visibility == "global", owner_filter))

    def _to_domain(self, record: MCPServerORM) -> MCPServerRecord:
        url = decrypt_url(record.url, record.url_encryption, self.cipher)
        headers = decrypt_secret_dict(record.headers, record.headers_encryption, self.cipher)
        env = decrypt_secret_dict(record.env, record.env_encryption, self.cipher)
        return record.to_domain(url, headers, env)

    async def list_all(self, scope: OwnerScope | None = None) -> list[MCPServerRecord]:
        stmt = self._apply_scope(select(MCPServerORM), scope).order_by(MCPServerORM.created_at)
        result = await self.db_session.execute(stmt)
        return [self._to_domain(r) for r in result.scalars().all()]

    async def get_by_id(
        self, server_id: str, scope: OwnerScope | None = None
    ) -> MCPServerRecord | None:
        stmt = self._apply_scope(select(MCPServerORM).where(MCPServerORM.id == server_id), scope)
        result = await self.db_session.execute(stmt)
        record = result.scalar_one_or_none()
        return self._to_domain(record) if record else None

    async def get_by_name(
        self, name: str, scope: OwnerScope | None = None
    ) -> MCPServerRecord | None:
        stmt = self._apply_scope(select(MCPServerORM).where(MCPServerORM.name == name), scope)
        result = await self.db_session.execute(stmt)
        record = result.scalar_one_or_none()
        return self._to_domain(record) if record else None

    async def exists_global_name(self, name: str) -> bool:
        stmt = select(MCPServerORM.id).where(
            MCPServerORM.name == name,
            MCPServerORM.visibility == "global",
        )
        result = await self.db_session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def save(
        self,
        record: MCPServerRecord,
        encrypted_url: str | None,
        url_encryption: str,
        encrypted_headers: dict | None,
        headers_encryption: str,
        encrypted_env: dict | None,
        env_encryption: str,
    ) -> None:
        result = await self.db_session.execute(
            select(MCPServerORM).where(MCPServerORM.id == record.id)
        )
        existing = result.scalar_one_or_none()
        # Secrets the update no longer references go with the old value.
        released = _secret_ids(self._to_domain(existing) if existing else None) - _secret_ids(
            record
        )
        record.updated_at = datetime.now(UTC)
        if existing:
            existing.name = record.name
            existing.transport = record.transport.value
            existing.enabled = record.enabled
            existing.description = record.description
            existing.command = record.command
            existing.args = record.args
            existing.url = encrypted_url if encrypted_url is not None else record.url
            existing.url_encryption = url_encryption
            existing.headers = encrypted_headers
            existing.headers_encryption = headers_encryption
            existing.env = encrypted_env
            existing.env_encryption = env_encryption
            existing.extra = record.transport_options
            existing.tool_policies = {
                name: policy.model_dump(mode="json")
                for name, policy in record.tool_policies.items()
            }
            existing.owner_user_id = record.owner_user_id
            existing.team_id = record.team_id
            existing.visibility = (
                record.visibility.value
                if hasattr(record.visibility, "value")
                else record.visibility
            )
            existing.updated_at = record.updated_at
        else:
            self.db_session.add(
                MCPServerORM(
                    id=record.id,
                    name=record.name,
                    transport=record.transport.value,
                    enabled=record.enabled,
                    description=record.description,
                    command=record.command,
                    args=record.args,
                    url=encrypted_url if encrypted_url is not None else record.url,
                    url_encryption=url_encryption,
                    headers=encrypted_headers,
                    headers_encryption=headers_encryption,
                    env=encrypted_env,
                    env_encryption=env_encryption,
                    extra=record.transport_options,
                    tool_policies={
                        name: policy.model_dump(mode="json")
                        for name, policy in record.tool_policies.items()
                    },
                    owner_user_id=record.owner_user_id,
                    team_id=record.team_id,
                    visibility=record.visibility.value
                    if hasattr(record.visibility, "value")
                    else record.visibility,
                )
            )
        await self._delete_secrets(released)

    async def delete_by_id(self, server_id: str) -> None:
        result = await self.db_session.execute(
            select(MCPServerORM).where(MCPServerORM.id == server_id)
        )
        existing = result.scalar_one_or_none()
        released = _secret_ids(self._to_domain(existing) if existing else None)
        await self.db_session.execute(delete(MCPServerORM).where(MCPServerORM.id == server_id))
        await self._delete_secrets(released)

    async def _delete_secrets(self, secret_ids: set[UUID]) -> None:
        if secret_ids:
            await self.db_session.execute(
                delete(IntegrationSecretORM).where(IntegrationSecretORM.id.in_(sorted(secret_ids)))
            )


class DBA2AServerRepository(A2AServerRepository):
    def __init__(self, db_session: AsyncSession) -> None:
        self.db_session = db_session

    def _apply_scope(self, stmt, scope: OwnerScope | None):
        """scope=None means global-only, unlike inference resource repositories."""
        if scope is None:
            return stmt.where(A2AServerORM.visibility == "global")
        if scope.type == OwnerScopeType.TEAM:
            owner_filter = A2AServerORM.team_id == scope.team_id
        else:
            owner_filter = (A2AServerORM.owner_user_id == scope.user_id) & A2AServerORM.team_id.is_(
                None
            )
        return stmt.where(or_(A2AServerORM.visibility == "global", owner_filter))

    async def list_all(self, scope: OwnerScope | None = None) -> list[A2AServerRecord]:
        stmt = self._apply_scope(select(A2AServerORM), scope).order_by(A2AServerORM.created_at)
        result = await self.db_session.execute(stmt)
        return [r.to_domain() for r in result.scalars().all()]

    async def get_by_id(
        self, server_id: str, scope: OwnerScope | None = None
    ) -> A2AServerRecord | None:
        stmt = self._apply_scope(select(A2AServerORM).where(A2AServerORM.id == server_id), scope)
        result = await self.db_session.execute(stmt)
        record = result.scalar_one_or_none()
        return record.to_domain() if record else None

    async def save(self, record: A2AServerRecord) -> None:
        result = await self.db_session.execute(
            select(A2AServerORM).where(A2AServerORM.id == record.id)
        )
        existing = result.scalar_one_or_none()
        record.updated_at = datetime.now(UTC)
        if existing:
            existing.base_url = record.base_url
            existing.enabled = record.enabled
            existing.tool_policies = {
                name: policy.model_dump(mode="json")
                for name, policy in record.tool_policies.items()
            }
            existing.owner_user_id = record.owner_user_id
            existing.team_id = record.team_id
            existing.visibility = (
                record.visibility.value
                if hasattr(record.visibility, "value")
                else record.visibility
            )
            existing.updated_at = record.updated_at
        else:
            self.db_session.add(
                A2AServerORM(
                    id=record.id,
                    base_url=record.base_url,
                    enabled=record.enabled,
                    tool_policies={
                        name: policy.model_dump(mode="json")
                        for name, policy in record.tool_policies.items()
                    },
                    owner_user_id=record.owner_user_id,
                    team_id=record.team_id,
                    visibility=record.visibility.value
                    if hasattr(record.visibility, "value")
                    else record.visibility,
                )
            )

    async def delete_by_id(self, server_id: str) -> None:
        await self.db_session.execute(delete(A2AServerORM).where(A2AServerORM.id == server_id))
