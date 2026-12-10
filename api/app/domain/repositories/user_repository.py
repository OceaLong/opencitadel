from abc import ABC, abstractmethod
from datetime import datetime

from app.domain.models.user import User


class UserRepository(ABC):
    @abstractmethod
    async def get_by_id(self, user_id: str) -> User | None: ...

    @abstractmethod
    async def lock_against_sends(self, user_id: str) -> None:
        """Take the user row exclusively before changing or deleting the user.

        A tool send for a Run this user requested holds the row ``FOR KEY
        SHARE`` (P4-05 grant guard) until it returns: wait a bounded time,
        then fail as busy (409) holding nothing else. Call it first.
        """

    @abstractmethod
    async def list_by_ids(self, user_ids: list[str]) -> list[User]: ...

    @abstractmethod
    async def get_by_email(self, email: str) -> User | None: ...

    @abstractmethod
    async def get_by_username(self, username: str) -> User | None: ...

    @abstractmethod
    async def list(self, limit: int = 100, offset: int = 0) -> list[User]: ...

    @abstractmethod
    async def count(self) -> int: ...

    @abstractmethod
    async def count_by_role(self) -> dict[str, int]:
        """Count users grouped by global_role (e.g. {'admin': 1, 'user': 3})."""
        ...

    @abstractmethod
    async def count_by_status(self) -> dict[str, int]: ...

    @abstractmethod
    async def delete_owned_resources(self, user_id: str) -> None: ...

    @abstractmethod
    async def transfer_personal_resources_to_team(self, user_id: str, team_id: str) -> int:
        """Reassign the user's personal resources (team_id IS NULL) to a team.

        Only rows the user owns individually (``owner_user_id = user_id`` and
        ``team_id IS NULL``) are moved; owner_user_id is preserved. Returns the
        number of rows reassigned. Must run under a system/admin authorization
        scope because it crosses the personal-ownership RLS predicate.
        """
        ...

    @abstractmethod
    async def revoke_security_material(self, user_id: str) -> None: ...

    @abstractmethod
    async def save(self, user: User) -> None: ...

    @abstractmethod
    async def delete_by_id(self, user_id: str) -> None: ...

    @abstractmethod
    async def replace_password(
        self,
        user_id: str,
        *,
        expected_hash: str | None,
        expected_version: int,
        password_hash: str,
    ) -> bool:
        """Compare-and-swap credentials, atomically incrementing token_version."""
        ...

    @abstractmethod
    async def update_last_login(self, user_id: str, last_login_at: datetime) -> None: ...
