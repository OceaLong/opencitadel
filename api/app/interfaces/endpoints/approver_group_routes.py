"""Team approver groups (Phase 4): who besides team OWNER/ADMIN may decide approvals."""

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.application.services.approver_group_service import ApproverGroupService
from app.domain.models.approver_group import ApproverGroup
from app.domain.models.scope import Principal
from app.interfaces.auth_dependencies import get_current_principal
from app.interfaces.schemas import Response
from app.interfaces.service_dependencies import get_approver_group_service

router = APIRouter(prefix="/teams/{team_id}/approver-groups", tags=["审批组"])


class ApproverGroupNameRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)


class ApproverGroupMemberItem(BaseModel):
    user_id: str
    added_by: str
    added_at: datetime


class ApproverGroupItem(BaseModel):
    id: str
    team_id: str
    name: str
    created_by: str
    created_at: datetime
    members: list[ApproverGroupMemberItem]


class ApproverGroupListResponse(BaseModel):
    items: list[ApproverGroupItem]


def _item(group: ApproverGroup) -> ApproverGroupItem:
    return ApproverGroupItem(
        id=group.id,
        team_id=group.team_id,
        name=group.name,
        created_by=group.created_by,
        created_at=group.created_at,
        members=[
            ApproverGroupMemberItem(
                user_id=member.user_id, added_by=member.added_by, added_at=member.added_at
            )
            for member in group.members
        ],
    )


@router.get("", response_model=Response[ApproverGroupListResponse])
async def list_approver_groups(
    team_id: str,
    principal: Principal = Depends(get_current_principal),
    service: ApproverGroupService = Depends(get_approver_group_service),
) -> Response[ApproverGroupListResponse]:
    groups = await service.list_groups(team_id=team_id, actor=principal)
    return Response.success(ApproverGroupListResponse(items=[_item(group) for group in groups]))


@router.post("", response_model=Response[ApproverGroupItem])
async def create_approver_group(
    team_id: str,
    body: ApproverGroupNameRequest,
    principal: Principal = Depends(get_current_principal),
    service: ApproverGroupService = Depends(get_approver_group_service),
) -> Response[ApproverGroupItem]:
    group = await service.create_group(team_id=team_id, name=body.name, actor=principal)
    return Response.success(_item(group))


@router.patch("/{group_id}", response_model=Response[ApproverGroupItem])
async def rename_approver_group(
    team_id: str,
    group_id: str,
    body: ApproverGroupNameRequest,
    principal: Principal = Depends(get_current_principal),
    service: ApproverGroupService = Depends(get_approver_group_service),
) -> Response[ApproverGroupItem]:
    group = await service.rename_group(
        team_id=team_id, group_id=group_id, name=body.name, actor=principal
    )
    return Response.success(_item(group))


@router.delete("/{group_id}", response_model=Response[None])
async def delete_approver_group(
    team_id: str,
    group_id: str,
    principal: Principal = Depends(get_current_principal),
    service: ApproverGroupService = Depends(get_approver_group_service),
) -> Response[None]:
    await service.delete_group(team_id=team_id, group_id=group_id, actor=principal)
    return Response.success()


@router.put("/{group_id}/members/{user_id}", response_model=Response[ApproverGroupItem])
async def add_approver_group_member(
    team_id: str,
    group_id: str,
    user_id: str,
    principal: Principal = Depends(get_current_principal),
    service: ApproverGroupService = Depends(get_approver_group_service),
) -> Response[ApproverGroupItem]:
    group = await service.add_member(
        team_id=team_id, group_id=group_id, user_id=user_id, actor=principal
    )
    return Response.success(_item(group))


@router.delete("/{group_id}/members/{user_id}", response_model=Response[ApproverGroupItem])
async def remove_approver_group_member(
    team_id: str,
    group_id: str,
    user_id: str,
    principal: Principal = Depends(get_current_principal),
    service: ApproverGroupService = Depends(get_approver_group_service),
) -> Response[ApproverGroupItem]:
    group = await service.remove_member(
        team_id=team_id, group_id=group_id, user_id=user_id, actor=principal
    )
    return Response.success(_item(group))
