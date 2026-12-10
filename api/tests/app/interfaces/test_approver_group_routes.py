"""/teams/{team_id}/approver-groups: OWNER/ADMIN-only CRUD with audited denials.

A bare FastAPI app with the real router and the real ``ApproverGroupService``;
the unit of work is an in-memory double holding team members and groups.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.services.approver_group_service import ApproverGroupService
from app.domain.models.approver_group import ApproverGroup, ApproverGroupMember
from app.domain.models.authorization import AuthorizationMode
from app.domain.models.scope import Principal
from app.domain.models.team import TeamMember, TeamRole
from app.domain.models.user import GlobalRole
from app.domain.repositories.approver_group_repository import ApproverStanding
from app.interfaces.auth_dependencies import get_current_principal
from app.interfaces.endpoints import approver_group_routes
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.service_dependencies import get_approver_group_service

TEAM = "team-a"


class Groups:
    def __init__(self, journal):
        self.rows: dict[str, ApproverGroup] = {}
        self.journal = journal

    async def lock_team_approvers(self, team_id, *, exclusive):
        self.journal.append(("lock", team_id, exclusive))

    async def approver_standing(self, team_id, user_id):  # pragma: no cover - not routed
        return ApproverStanding(team_role=None, group_member=False)

    async def list_for_team(self, team_id):
        return [group for group in self.rows.values() if group.team_id == team_id]

    async def get(self, team_id, group_id):
        group = self.rows.get(group_id)
        return group if group is not None and group.team_id == team_id else None

    async def name_taken(self, team_id, name, *, excluding=None):
        return any(
            group.team_id == team_id and group.name == name and group.id != excluding
            for group in self.rows.values()
        )

    async def save(self, group):
        self.rows[group.id] = group

    async def rename(self, team_id, group_id, name):
        self.rows[group_id] = self.rows[group_id].model_copy(update={"name": name})

    async def delete(self, team_id, group_id):
        self.rows.pop(group_id)

    async def add_member(self, member: ApproverGroupMember):
        group = self.rows[member.group_id]
        if any(item.user_id == member.user_id for item in group.members):
            return
        self.rows[group.id] = group.model_copy(update={"members": (*group.members, member)})

    async def remove_member(self, group_id, user_id):
        group = self.rows[group_id]
        kept = tuple(item for item in group.members if item.user_id != user_id)
        self.rows[group_id] = group.model_copy(update={"members": kept})
        return len(kept) != len(group.members)


@pytest.fixture
def world():
    journal: list = []
    members = {
        (TEAM, "owner"): TeamMember(team_id=TEAM, user_id="owner", role=TeamRole.OWNER),
        (TEAM, "admin"): TeamMember(team_id=TEAM, user_id="admin", role=TeamRole.ADMIN),
        (TEAM, "member"): TeamMember(team_id=TEAM, user_id="member", role=TeamRole.MEMBER),
    }
    groups = Groups(journal)
    team = SimpleNamespace(
        get_member=AsyncMock(side_effect=lambda team_id, user_id: members.get((team_id, user_id)))
    )
    auths: list = []

    @asynccontextmanager
    async def uow_factory(authorization_context=None):
        auths.append(authorization_context)
        yield SimpleNamespace(approver_groups=groups, team=team, commit=AsyncMock())

    audit = SimpleNamespace(record=AsyncMock())
    service = ApproverGroupService(uow_factory=uow_factory, audit_service=audit)
    state = SimpleNamespace(
        principal=Principal(user_id="owner", team_roles={TEAM: TeamRole.OWNER}),
        groups=groups,
        audit=audit,
        auths=auths,
        journal=journal,
    )
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(approver_group_routes.router)
    app.dependency_overrides[get_current_principal] = lambda: state.principal
    app.dependency_overrides[get_approver_group_service] = lambda: service
    with TestClient(app) as client:
        state.client = client
        yield state


def _as(world, user_id, role=None, *, global_role=GlobalRole.USER, team=TEAM):
    world.principal = Principal(
        user_id=user_id,
        global_role=global_role,
        team_roles={team: role} if role is not None else {},
    )


def test_owner_creates_lists_renames_and_deletes_a_group(world):
    client = world.client
    created = client.post(f"/teams/{TEAM}/approver-groups", json={"name": "SRE on-call"})
    assert created.status_code == 200, created.text
    group = created.json()["data"]
    assert group["name"] == "SRE on-call"
    assert group["team_id"] == TEAM
    assert group["created_by"] == "owner"
    assert group["members"] == []

    duplicate = client.post(f"/teams/{TEAM}/approver-groups", json={"name": "SRE on-call"})
    assert duplicate.status_code == 409

    added = client.put(f"/teams/{TEAM}/approver-groups/{group['id']}/members/member")
    assert added.status_code == 200, added.text
    assert [item["user_id"] for item in added.json()["data"]["members"]] == ["member"]
    assert added.json()["data"]["members"][0]["added_by"] == "owner"

    listed = client.get(f"/teams/{TEAM}/approver-groups")
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["data"]["items"]] == [group["id"]]

    renamed = client.patch(
        f"/teams/{TEAM}/approver-groups/{group['id']}", json={"name": "Release approvers"}
    )
    assert renamed.json()["data"]["name"] == "Release approvers"

    removed = client.delete(f"/teams/{TEAM}/approver-groups/{group['id']}/members/member")
    assert removed.json()["data"]["members"] == []
    assert client.delete(f"/teams/{TEAM}/approver-groups/{group['id']}").status_code == 200
    assert client.get(f"/teams/{TEAM}/approver-groups").json()["data"]["items"] == []

    # Every standing change takes the team's approver lock exclusively.
    assert ("lock", TEAM, True) in world.journal
    assert all(entry == ("lock", TEAM, True) for entry in world.journal)
    actions = [call.args[0].action for call in world.audit.record.call_args_list]
    assert actions == [
        "approver_group.created",
        "approver_group.member_added",
        "approver_group.renamed",
        "approver_group.member_removed",
        "approver_group.deleted",
    ]


def test_admin_may_manage_and_only_team_members_can_join(world):
    _as(world, "admin", TeamRole.ADMIN)
    group = world.client.post(f"/teams/{TEAM}/approver-groups", json={"name": "Ops"})
    assert group.status_code == 200
    group_id = group.json()["data"]["id"]
    outsider = world.client.put(f"/teams/{TEAM}/approver-groups/{group_id}/members/stranger")
    assert outsider.status_code == 400
    missing = world.client.put(f"/teams/{TEAM}/approver-groups/unknown/members/member")
    assert missing.status_code == 404


@pytest.mark.parametrize(
    ("user_id", "role", "global_role"),
    [
        ("member", TeamRole.MEMBER, GlobalRole.USER),
        ("outsider", None, GlobalRole.USER),
        ("auditor", None, GlobalRole.AUDITOR),
    ],
)
def test_non_admins_are_refused_and_the_denial_is_audited(world, user_id, role, global_role):
    _as(world, user_id, role, global_role=global_role)
    for response in (
        world.client.get(f"/teams/{TEAM}/approver-groups"),
        world.client.post(f"/teams/{TEAM}/approver-groups", json={"name": "Sneaky"}),
    ):
        assert response.status_code == 403, response.text
    assert world.groups.rows == {}
    denials = [call.args[0] for call in world.audit.record.call_args_list]
    assert [log.action for log in denials] == ["approver_group.access_denied"] * 2
    assert {log.actor_user_id for log in denials} == {user_id}
    assert {log.team_id for log in denials} == {TEAM}
    assert [log.metadata["operation"] for log in denials] == ["list", "create"]


def test_reads_run_in_the_team_scope_and_writes_under_the_service_boundary(world):
    world.client.get(f"/teams/{TEAM}/approver-groups")
    world.client.post(f"/teams/{TEAM}/approver-groups", json={"name": "Ops"})
    read, write = world.auths
    # Listing is a user-mode read scoped to the team (RLS proves isolation).
    assert read.mode is AuthorizationMode.USER
    assert read.team_id == TEAM
    # Membership checks of other users need the system scope, like TeamService.
    assert write.mode is AuthorizationMode.SYSTEM
