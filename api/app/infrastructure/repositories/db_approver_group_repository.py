"""PostgreSQL approver groups; every query runs under the caller's row-level security."""

from __future__ import annotations

import hashlib

from sqlalchemy import delete, exists, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models.approver_group import ApproverGroup, ApproverGroupMember
from app.domain.models.team import TeamRole
from app.domain.repositories.approver_group_repository import (
    ApproverGroupRepository,
    ApproverStanding,
)
from app.infrastructure.models.approver_group import ApproverGroupMemberORM, ApproverGroupORM
from app.infrastructure.models.team import TeamMemberORM


def approver_lock_key(team_id: str) -> int:
    """Advisory lock key of one team's approver standings."""
    digest = hashlib.sha256(f"approver-standing:{team_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


async def lock_team_approvers(session: AsyncSession, team_id: str, *, exclusive: bool) -> None:
    # Advisory, not row locks: user-mode sessions cannot take FOR SHARE on
    # team_members (its UPDATE policy is system/admin only), and a lock must
    # also cover a standing that does not exist yet (a member being added).
    function = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
    await session.execute(text(f"SELECT {function}(:key)"), {"key": approver_lock_key(team_id)})


async def lock_user_teams_approvers(session: AsyncSession, user_id: str) -> None:
    """Exclusive approver lock of every team the user belongs to, in team_id order.

    Taken before a user-wide membership change (user deletion, disable or
    anonymize revoking every membership); the fixed order keeps two such
    changes from deadlocking each other.
    """
    team_ids = (
        await session.scalars(
            select(TeamMemberORM.team_id)
            .where(TeamMemberORM.user_id == user_id)
            .order_by(TeamMemberORM.team_id)
        )
    ).all()
    for team_id in team_ids:
        await lock_team_approvers(session, team_id, exclusive=True)


async def drop_group_memberships(
    session: AsyncSession, user_id: str, *, team_id: str | None = None
) -> None:
    """Forget a user's approver-group rows (one team, or all), so rejoining re-grants nothing."""
    statement = delete(ApproverGroupMemberORM).where(ApproverGroupMemberORM.user_id == user_id)
    if team_id is not None:
        statement = statement.where(
            ApproverGroupMemberORM.group_id.in_(
                select(ApproverGroupORM.id).where(ApproverGroupORM.team_id == team_id)
            )
        )
    await session.execute(statement)


class DBApproverGroupRepository(ApproverGroupRepository):
    def __init__(self, db_session: AsyncSession) -> None:
        self.db_session = db_session

    async def lock_team_approvers(self, team_id: str, *, exclusive: bool) -> None:
        await lock_team_approvers(self.db_session, team_id, exclusive=exclusive)

    async def approver_standing(self, team_id: str, user_id: str) -> ApproverStanding:
        role = await self.db_session.scalar(
            select(TeamMemberORM.role).where(
                TeamMemberORM.team_id == team_id, TeamMemberORM.user_id == user_id
            )
        )
        grouped = await self.db_session.scalar(
            select(
                exists().where(
                    ApproverGroupMemberORM.user_id == user_id,
                    ApproverGroupMemberORM.group_id == ApproverGroupORM.id,
                    ApproverGroupORM.team_id == team_id,
                )
            )
        )
        return ApproverStanding(
            team_role=TeamRole(role) if role is not None else None,
            group_member=bool(grouped),
        )

    async def list_for_team(self, team_id: str) -> list[ApproverGroup]:
        rows = (
            await self.db_session.scalars(
                select(ApproverGroupORM)
                .where(ApproverGroupORM.team_id == team_id)
                .order_by(ApproverGroupORM.created_at, ApproverGroupORM.id)
            )
        ).all()
        members = await self._members([row.id for row in rows])
        return [self._group(row, members.get(row.id, ())) for row in rows]

    async def get(self, team_id: str, group_id: str) -> ApproverGroup | None:
        row = await self.db_session.scalar(
            select(ApproverGroupORM).where(
                ApproverGroupORM.id == group_id, ApproverGroupORM.team_id == team_id
            )
        )
        if row is None:
            return None
        members = await self._members([row.id])
        return self._group(row, members.get(row.id, ()))

    async def name_taken(self, team_id: str, name: str, *, excluding: str | None = None) -> bool:
        clauses = [ApproverGroupORM.team_id == team_id, ApproverGroupORM.name == name]
        if excluding is not None:
            clauses.append(ApproverGroupORM.id != excluding)
        return bool(await self.db_session.scalar(select(exists().where(*clauses))))

    async def save(self, group: ApproverGroup) -> None:
        self.db_session.add(
            ApproverGroupORM(
                id=group.id,
                team_id=group.team_id,
                name=group.name,
                created_by=group.created_by,
                created_at=group.created_at,
            )
        )
        await self.db_session.flush()

    async def rename(self, team_id: str, group_id: str, name: str) -> None:
        await self.db_session.execute(
            update(ApproverGroupORM)
            .where(ApproverGroupORM.id == group_id, ApproverGroupORM.team_id == team_id)
            .values(name=name)
        )

    async def delete(self, team_id: str, group_id: str) -> None:
        await self.db_session.execute(
            delete(ApproverGroupORM).where(
                ApproverGroupORM.id == group_id, ApproverGroupORM.team_id == team_id
            )
        )

    async def add_member(self, member: ApproverGroupMember) -> None:
        await self.db_session.execute(
            pg_insert(ApproverGroupMemberORM)
            .values(
                group_id=member.group_id,
                user_id=member.user_id,
                added_by=member.added_by,
                added_at=member.added_at,
            )
            .on_conflict_do_nothing(index_elements=["group_id", "user_id"])
        )

    async def remove_member(self, group_id: str, user_id: str) -> bool:
        result = await self.db_session.execute(
            delete(ApproverGroupMemberORM).where(
                ApproverGroupMemberORM.group_id == group_id,
                ApproverGroupMemberORM.user_id == user_id,
            )
        )
        return bool(result.rowcount)

    async def _members(self, group_ids: list[str]) -> dict[str, tuple[ApproverGroupMember, ...]]:
        if not group_ids:
            return {}
        rows = (
            await self.db_session.scalars(
                select(ApproverGroupMemberORM)
                .where(ApproverGroupMemberORM.group_id.in_(group_ids))
                .order_by(ApproverGroupMemberORM.added_at, ApproverGroupMemberORM.user_id)
            )
        ).all()
        members: dict[str, list[ApproverGroupMember]] = {}
        for row in rows:
            members.setdefault(row.group_id, []).append(
                ApproverGroupMember(
                    group_id=row.group_id,
                    user_id=row.user_id,
                    added_by=row.added_by,
                    added_at=row.added_at,
                )
            )
        return {key: tuple(value) for key, value in members.items()}

    @staticmethod
    def _group(row: ApproverGroupORM, members) -> ApproverGroup:
        return ApproverGroup(
            id=row.id,
            team_id=row.team_id,
            name=row.name,
            created_by=row.created_by,
            created_at=row.created_at,
            members=tuple(members),
        )


__all__ = [
    "DBApproverGroupRepository",
    "approver_lock_key",
    "drop_group_memberships",
    "lock_team_approvers",
    "lock_user_teams_approvers",
]
