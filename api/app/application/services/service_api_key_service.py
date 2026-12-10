from collections.abc import Callable, Sequence
from dataclasses import dataclass

from app.application.ports.crypto import ServiceKeyPort
from app.domain.errors import BadRequestError, ForbiddenError, NotFoundError
from app.domain.models.scope import Principal
from app.domain.models.service_api_key import ServiceApiKey, is_known_scope
from app.domain.repositories.uow import IUnitOfWork


@dataclass(frozen=True)
class CreatedServiceApiKey:
    key: ServiceApiKey
    plaintext: str


class ServiceApiKeyService:
    def __init__(
        self,
        uow_factory: Callable[[], IUnitOfWork],
        hasher: ServiceKeyPort,
    ) -> None:
        self._uow_factory = uow_factory
        self._hasher = hasher

    async def create_key(
        self,
        *,
        principal: Principal,
        name: str,
        scopes: Sequence[str],
        team_id: str | None = None,
    ) -> CreatedServiceApiKey:
        """Mint a scoped key; its plaintext is returned here and never again.

        A new key must declare at least one known scope; an auditor may not
        create one (no write scope, and an auditor-owned key never
        authenticates); a key may only be bound to a team its creator is a
        member of.
        """
        declared = tuple(sorted(set(scopes)))
        if not declared:
            raise BadRequestError("服务 API Key 必须声明至少一个权限范围")
        unknown = [scope for scope in declared if not is_known_scope(scope)]
        if unknown:
            raise BadRequestError(f"未知的服务 API Key 权限范围：{', '.join(unknown)}")
        if principal.is_auditor:
            # Never a write scope; and authentication refuses every key an
            # auditor owns, so even a read-only key would be unusable.
            raise ForbiddenError(
                "审计员为只读角色，不能创建服务 API Key（审计员的密钥无法用于认证）"
            )
        if team_id is not None and team_id not in principal.team_roles:
            raise ForbiddenError("无权访问该工作区", error_key="errors.workspaceAccessDenied")
        generated = self._hasher.generate()
        key = ServiceApiKey(
            owner_user_id=principal.user_id,
            name=name,
            key_hash=generated.key_hash,
            prefix=generated.prefix,
            scopes=declared,
            team_id=team_id,
        )
        async with self._uow_factory() as uow:
            await uow.service_api_key.save(key)
            await uow.commit()
        return CreatedServiceApiKey(key=key, plaintext=generated.plaintext)

    async def list_keys(self, user_id: str) -> list[ServiceApiKey]:
        async with self._uow_factory() as uow:
            return await uow.service_api_key.list_for_user(user_id)

    async def rotate_key(self, *, user_id: str, key_id: str) -> CreatedServiceApiKey:
        """换发同一 Key 的密钥材料：旧明文立即失效，返回新明文（仅此一次可见）。"""
        generated = self._hasher.generate()
        async with self._uow_factory() as uow:
            key = await uow.service_api_key.rotate(
                key_id,
                user_id,
                key_hash=generated.key_hash,
                prefix=generated.prefix,
            )
            if key is None:
                raise NotFoundError("服务 API Key 不存在或已撤销")
            await uow.commit()
        return CreatedServiceApiKey(key=key, plaintext=generated.plaintext)

    async def revoke_key(self, *, user_id: str, key_id: str) -> None:
        async with self._uow_factory() as uow:
            await uow.service_api_key.revoke(key_id, user_id)
            await uow.commit()
