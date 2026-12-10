from abc import ABC, abstractmethod

from app.domain.models.service_api_key import ServiceApiKey


class ServiceApiKeyRepository(ABC):
    @abstractmethod
    async def get_by_hash(self, key_hash: str) -> ServiceApiKey | None: ...

    @abstractmethod
    async def list_for_user(self, user_id: str) -> list[ServiceApiKey]: ...

    @abstractmethod
    async def save(self, key: ServiceApiKey) -> None: ...

    @abstractmethod
    async def rotate(
        self, key_id: str, user_id: str, *, key_hash: str, prefix: str
    ) -> ServiceApiKey | None: ...

    @abstractmethod
    async def record_task(self, key_id: str, session_id: str) -> None:
        """Remember that this key started the A2A task (session)."""

    @abstractmethod
    async def started_task(self, key_id: str, session_id: str) -> bool: ...

    @abstractmethod
    async def revoke(self, key_id: str, user_id: str) -> None: ...

    @abstractmethod
    async def lock_active_for_decision(self, key_id: str) -> ServiceApiKey | None:
        """The key if still unrevoked and unexpired, share-locked until commit.

        A revocation committed first is seen; one issued later waits for the
        deciding transaction to commit."""
