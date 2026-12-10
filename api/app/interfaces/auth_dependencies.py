from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import Depends, Header, Request

from app.application.ports.crypto import CsrfPort, ServiceKeyPort
from app.application.request_context import get_request_id
from app.application.security.authorization_context import (
    authorization_scope,
    get_authorization_context,
    set_authorization_context,
)
from app.domain.errors import ForbiddenError, UnauthorizedError
from app.domain.models.authorization import AuthorizationContext, AuthorizationMode
from app.domain.models.scope import OwnerScope, Principal, WorkspaceContext
from app.domain.models.service_api_key import (
    ServiceApiKey,
    ServiceKeyApprover,
    service_key_approver_id,
)
from app.domain.models.user import GlobalRole
from app.domain.repositories.uow import UnitOfWorkFactory
from app.domain.utils.time_utils import utc_now
from app.interfaces.auth_context import get_principal, set_principal
from app.interfaces.observability.security_metrics import record_service_key_auth_failure
from app.interfaces.service_dependencies import (
    get_csrf_service,
    get_service_key_hasher,
    get_uow_factory,
)


async def get_current_principal() -> Principal:
    principal = get_principal()
    if principal is None:
        raise UnauthorizedError()
    if get_authorization_context().mode == AuthorizationMode.ANONYMOUS:
        set_authorization_context(
            AuthorizationContext.for_principal(
                principal,
                request_id=get_request_id() or "",
            )
        )
    return principal


async def require_admin() -> Principal:
    principal = await get_current_principal()
    if not principal.is_admin:
        raise ForbiddenError("需要管理员权限", error_key="errors.adminRequired")
    return principal


async def require_auditor_or_admin() -> Principal:
    principal = await get_current_principal()
    if not (principal.is_admin or principal.is_auditor):
        raise ForbiddenError("需要管理员或审计员权限")
    return principal


async def require_non_auditor() -> Principal:
    principal = await get_current_principal()
    if principal.is_auditor:
        raise ForbiddenError("审计员为只读角色，无法执行此操作")
    return principal


async def enforce_auditor_read_only(
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> Principal:
    """Default-deny all authenticated mutations for the read-only auditor role."""
    if principal.is_auditor and request.method.upper() not in {
        "GET",
        "HEAD",
        "OPTIONS",
    }:
        raise ForbiddenError("审计员为只读角色，无法执行此操作")
    return principal


async def get_workspace_context(
    request: Request,
    x_workspace_id: str | None = Header(default=None, alias="X-Workspace-Id"),
) -> WorkspaceContext:
    principal = await get_current_principal()
    request.state.user_id = principal.user_id
    workspace_id = (x_workspace_id or "").strip()
    if not workspace_id:
        context = WorkspaceContext(
            principal=principal,
            scope=OwnerScope.personal(principal.user_id),
        )
        set_authorization_context(
            AuthorizationContext.for_principal(
                principal,
                scope=context.scope,
                request_id=get_request_id() or "",
            )
        )
        return context
    if workspace_id not in principal.team_roles:
        raise ForbiddenError("无权访问该工作区", error_key="errors.workspaceAccessDenied")
    request.state.workspace_id = workspace_id
    context = WorkspaceContext(
        principal=principal,
        scope=OwnerScope.team(principal.user_id, workspace_id),
    )
    set_authorization_context(
        AuthorizationContext.for_principal(
            principal,
            scope=context.scope,
            request_id=get_request_id() or "",
        )
    )
    return context


async def verify_csrf(
    request: Request,
    csrf: CsrfPort = Depends(get_csrf_service),
) -> None:
    csrf.verify_request(request)


@dataclass(frozen=True)
class ServiceKeyContext:
    """An authenticated service key: who owns it, where it acts, what it may do.

    ``principal`` is the owner (the identity Runs and reads execute as);
    ``owner_scope`` is the only workspace the key may act in -- its bound team,
    or the owner's personal workspace for an unbound key. ``approver`` is the
    distinct identity the key decides approvals as, never the owner.
    """

    key: ServiceApiKey
    principal: Principal
    owner_scope: OwnerScope

    @property
    def approver(self) -> Principal:
        return Principal(
            user_id=service_key_approver_id(self.key.id),
            global_role=self.principal.global_role,
        )

    @property
    def approver_key(self) -> ServiceKeyApprover:
        """The key as an approver (decision ⑦): its id, owner and bound team."""
        return ServiceKeyApprover(
            key_id=self.key.id,
            owner_user_id=self.principal.user_id,
            team_id=self.key.team_id,
        )

    def require(self, scope: str) -> None:
        if not self.key.allows(scope):
            raise service_key_forbidden(
                "SERVICE_KEY_SCOPE_MISSING",
                f"服务 API Key 缺少权限范围：{scope}",
                scope=scope,
            )

    def require_declared(self, scope: str) -> None:
        """Like ``require`` but a ``legacy_full`` key does not qualify."""
        if not self.key.declares(scope):
            raise service_key_forbidden(
                "SERVICE_KEY_SCOPE_MISSING",
                f"服务 API Key 未显式声明权限范围：{scope}",
                scope=scope,
            )

    def require_any(self, *scopes: str) -> None:
        if not any(self.key.allows(scope) for scope in scopes):
            self.require(scopes[0])


def service_key_forbidden(code: str, msg: str, **extra: str) -> ForbiddenError:
    error = ForbiddenError(msg, error_key=None)
    error.data = {"code": code, **extra}
    return error


async def require_service_api_key(
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_workspace_id: str | None = Header(default=None, alias="X-Workspace-Id"),
    hasher: ServiceKeyPort = Depends(get_service_key_hasher),
    uow_factory: UnitOfWorkFactory = Depends(get_uow_factory),
) -> ServiceKeyContext:
    """Authenticate ``X-Api-Key`` and resolve the one workspace it may act in.

    A team-bound key acts only in its team, and only while its owner is still
    a member; naming another workspace (``X-Workspace-Id``) is refused. An
    unbound key acts only in its owner's personal workspace. Scope checks are
    the route's (``require_service_scope`` / ``ServiceKeyContext.require``).
    The key's plaintext is never logged.
    """
    if not x_api_key:
        record_service_key_auth_failure()
        raise UnauthorizedError("缺少服务 API Key")
    key_hash = hasher.hash(x_api_key)
    requested_workspace = (x_workspace_id or "").strip() or None
    # The service key is validated before any principal exists, so the lookup of
    # the key and its owning user runs under a trusted system scope; RLS on
    # service_api_keys / users would otherwise deny this pre-identity read.
    with authorization_scope(AuthorizationContext.system("service-api-key")):
        async with uow_factory() as uow:
            key = await uow.service_api_key.get_by_hash(key_hash)
            if not key:
                record_service_key_auth_failure()
                raise UnauthorizedError("服务 API Key 无效")
            user = await uow.user.get_by_id(key.owner_user_id)
            if not user or not user.is_active:
                record_service_key_auth_failure()
                raise UnauthorizedError("服务 API Key 所属账号不可用")
            if user.global_role == GlobalRole.AUDITOR:
                record_service_key_auth_failure("refused")
                raise ForbiddenError("审计员为只读角色，无法使用服务 API Key 执行操作")
            team_roles = {}
            if key.team_id is not None:
                member = (
                    await uow.team.get_member(key.team_id, user.id)
                    if requested_workspace in (None, key.team_id)
                    else None
                )
                if member is None:
                    record_service_key_auth_failure("refused")
                    raise service_key_forbidden(
                        "SERVICE_KEY_TEAM_MISMATCH", "服务 API Key 只能在其绑定的团队中使用"
                    )
                team_roles = {key.team_id: member.role}
            elif requested_workspace is not None:
                record_service_key_auth_failure("refused")
                raise service_key_forbidden(
                    "SERVICE_KEY_TEAM_MISMATCH", "未绑定团队的服务 API Key 只能在个人工作区使用"
                )
            principal = Principal(
                user_id=user.id,
                global_role=user.global_role,
                token_version=user.token_version,
                team_roles=team_roles,
            )
            # Record last use so admins can see which keys are live / stale. The
            # column existed but was never written.
            await uow.service_api_key.save(key.model_copy(update={"last_used_at": utc_now()}))
            await uow.commit()
    owner_scope = (
        OwnerScope.team(principal.user_id, key.team_id)
        if key.team_id is not None
        else OwnerScope.personal(principal.user_id)
    )
    set_principal(principal)
    set_authorization_context(
        AuthorizationContext.for_principal(
            principal,
            scope=owner_scope,
            request_id=get_request_id() or "",
        )
    )
    return ServiceKeyContext(key=key, principal=principal, owner_scope=owner_scope)


def require_declared_service_scope(scope: str) -> Callable[..., Awaitable[ServiceKeyContext]]:
    """Dependency: a key that explicitly declares ``scope`` (``legacy_full`` is not enough)."""

    async def dependency(
        key: ServiceKeyContext = Depends(require_service_api_key),
    ) -> ServiceKeyContext:
        key.require_declared(scope)
        return key

    return dependency


def require_service_scope(scope: str) -> Callable[..., Awaitable[ServiceKeyContext]]:
    """Dependency: an authenticated service key that holds ``scope``."""

    async def dependency(
        key: ServiceKeyContext = Depends(require_service_api_key),
    ) -> ServiceKeyContext:
        key.require(scope)
        return key

    return dependency
