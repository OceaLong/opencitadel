from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.domain.models.approver_group import ApproverGroup, ApproverGroupMember
from app.domain.models.team import TeamRole


@dataclass(frozen=True)
class ApproverStanding:
    """A user's live standing in a team, read for an approval decision."""

    team_role: TeamRole | None
    group_member: bool


class ApproverGroupRepository(ABC):
    @abstractmethod
    async def lock_team_approvers(self, team_id: str, *, exclusive: bool) -> None:
        """Transaction-scoped approver lock of one team.

        Decisions take it shared before reading standings; every change to a
        standing (group membership, team membership or role) takes it
        exclusive, so a standing cannot change between a decision's
        eligibility read and its commit.
        """

    @abstractmethod
    async def approver_standing(self, team_id: str, user_id: str) -> ApproverStanding: ...

    @abstractmethod
    async def list_for_team(self, team_id: str) -> list[ApproverGroup]: ...

    @abstractmethod
    async def get(self, team_id: str, group_id: str) -> ApproverGroup | None: ...

    @abstractmethod
    async def name_taken(
        self, team_id: str, name: str, *, excluding: str | None = None
    ) -> bool: ...

    @abstractmethod
    async def save(self, group: ApproverGroup) -> None: ...

    @abstractmethod
    async def rename(self, team_id: str, group_id: str, name: str) -> None: ...

    @abstractmethod
    async def delete(self, team_id: str, group_id: str) -> None: ...

    @abstractmethod
    async def add_member(self, member: ApproverGroupMember) -> None: ...

    @abstractmethod
    async def remove_member(self, group_id: str, user_id: str) -> bool: ...
