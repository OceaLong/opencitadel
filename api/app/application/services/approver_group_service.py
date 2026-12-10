"""Team approver groups: OWNER/ADMIN-managed sets of users who may decide approvals.

Listing runs in a user-mode unit of work scoped to the team, so row-level
security keeps other teams' groups invisible. Changes need to verify other
users' team membership, which ``team_members`` row security hides from user
mode, so (like ``TeamService``) they run under a system scope after the
OWNER/ADMIN check here, and take the team's approver lock exclusively so a
concurrent approval decision either sees the change or commits first.
Every refused access is audited.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Literal, NoReturn

from app.domain.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from app.domain.models.approver_group import ApproverGroup, ApproverGroupMember
from app.domain.models.audit_log import AuditLog
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import OwnerScope, Principal
from app.domain.models.team import TeamRole
from app.domain.repositories.uow import IUnitOfWork

_MANAGERS = frozenset({TeamRole.OWNER, TeamRole.ADMIN})
_RESOURCE = "approver_group"

Operation = Literal["list", "create", "rename", "delete", "add_member", "remove_member"]


class ApproverGroupService:
    def __init__(self, *, uow_factory: Callable[..., IUnitOfWork], audit_service) -> None:
        self._uow_factory = uow_factory
        self._audit = audit_service

    async def list_groups(self, *, team_id: str, actor: Principal) -> list[ApproverGroup]:
        if actor.is_auditor or team_id not in actor.team_roles:
            await self._deny(actor, team_id, "list")
        context = AuthorizationContext.for_principal(
            actor, scope=OwnerScope.team(actor.user_id, team_id)
        )
        async with self._uow_factory(authorization_context=context) as uow:
            allowed = await self._is_manager(uow, team_id, actor)
            groups = await uow.approver_groups.list_for_team(team_id) if allowed else []
        if not allowed:
            # Audited after the unit of work closes (no nested write unit of work).
            await self._deny(actor, team_id, "list")
        return groups

    async def create_group(self, *, team_id: str, name: str, actor: Principal) -> ApproverGroup:
        async with self._managed(team_id, actor, "create") as uow:
            name = _normalized(name)
            if await uow.approver_groups.name_taken(team_id, name):
                raise ConflictError("审批组名称已存在")
            group = ApproverGroup(team_id=team_id, name=name, created_by=actor.user_id)
            await uow.approver_groups.save(group)
            await uow.commit()
        await self._record(actor, team_id, "approver_group.created", group.id, {"name": name})
        return group

    async def rename_group(
        self, *, team_id: str, group_id: str, name: str, actor: Principal
    ) -> ApproverGroup:
        async with self._managed(team_id, actor, "rename") as uow:
            await self._group(uow, team_id, group_id)
            name = _normalized(name)
            if await uow.approver_groups.name_taken(team_id, name, excluding=group_id):
                raise ConflictError("审批组名称已存在")
            await uow.approver_groups.rename(team_id, group_id, name)
            group = await self._group(uow, team_id, group_id)
            await uow.commit()
        await self._record(actor, team_id, "approver_group.renamed", group_id, {"name": name})
        return group

    async def delete_group(self, *, team_id: str, group_id: str, actor: Principal) -> None:
        async with self._managed(team_id, actor, "delete") as uow:
            await self._group(uow, team_id, group_id)
            await uow.approver_groups.delete(team_id, group_id)
            await uow.commit()
        await self._record(actor, team_id, "approver_group.deleted", group_id, {})

    async def add_member(
        self, *, team_id: str, group_id: str, user_id: str, actor: Principal
    ) -> ApproverGroup:
        async with self._managed(team_id, actor, "add_member") as uow:
            await self._group(uow, team_id, group_id)
            if await uow.team.get_member(team_id, user_id) is None:
                raise BadRequestError("只能把团队成员加入审批组")
            await uow.approver_groups.add_member(
                ApproverGroupMember(group_id=group_id, user_id=user_id, added_by=actor.user_id)
            )
            group = await self._group(uow, team_id, group_id)
            await uow.commit()
        await self._record(
            actor, team_id, "approver_group.member_added", group_id, {"user_id": user_id}
        )
        return group

    async def remove_member(
        self, *, team_id: str, group_id: str, user_id: str, actor: Principal
    ) -> ApproverGroup:
        async with self._managed(team_id, actor, "remove_member") as uow:
            await self._group(uow, team_id, group_id)
            if not await uow.approver_groups.remove_member(group_id, user_id):
                raise NotFoundError("该用户不在审批组中")
            group = await self._group(uow, team_id, group_id)
            await uow.commit()
        await self._record(
            actor, team_id, "approver_group.member_removed", group_id, {"user_id": user_id}
        )
        return group

    @asynccontextmanager
    async def _managed(self, team_id: str, actor: Principal, operation: Operation):
        if actor.is_auditor or team_id not in actor.team_roles:
            await self._deny(actor, team_id, operation)
        async with self._uow_factory(
            authorization_context=AuthorizationContext.system("approver-groups")
        ) as uow:
            # Lock first: the actor's own standing cannot change under the check.
            await uow.approver_groups.lock_team_approvers(team_id, exclusive=True)
            if await self._is_manager(uow, team_id, actor):
                yield uow
                return
        # Audited after the unit of work closes (no nested write unit of work).
        await self._deny(actor, team_id, operation)

    @staticmethod
    async def _is_manager(uow, team_id: str, actor: Principal) -> bool:
        member = await uow.team.get_member(team_id, actor.user_id)
        return member is not None and member.role in _MANAGERS

    @staticmethod
    async def _group(uow, team_id: str, group_id: str) -> ApproverGroup:
        group = await uow.approver_groups.get(team_id, group_id)
        if group is None:
            raise NotFoundError("审批组不存在")
        return group

    async def _deny(self, actor: Principal, team_id: str, operation: Operation) -> NoReturn:
        await self._record(
            actor,
            team_id,
            "approver_group.access_denied",
            "",
            {"operation": operation, "reason": "team_owner_or_admin_required"},
        )
        raise ForbiddenError("需要团队所有者或管理员权限")

    async def _record(
        self, actor: Principal, team_id: str, action: str, group_id: str, metadata: dict
    ) -> None:
        await self._audit.record(
            AuditLog(
                actor_user_id=actor.user_id,
                action=action,
                resource_type=_RESOURCE,
                resource_id=group_id,
                team_id=team_id,
                metadata={"team_id": team_id, **metadata},
            )
        )


def _normalized(name: str) -> str:
    cleaned = name.strip()
    if not cleaned or len(cleaned) > 128:
        raise BadRequestError("审批组名称需为 1～128 个字符")
    return cleaned


__all__ = ["ApproverGroupService"]
