"""In-memory integration-secret store for application-service tests."""

from contextlib import asynccontextmanager
from uuid import UUID

from app.application.services.integration_secret_resolver import IntegrationSecretResolver
from app.application.services.integration_secret_service import (
    IntegrationSecretService,
    StoredSecret,
)
from app.infrastructure.security.kek_cipher import KekCipher

# Test-only key material (URL-safe base64 of 48 random bytes).
TEST_KEK = "Hq3vZ0pNw7Ls9cXk2RtY8bFm4JdGaE1uQiO6hWnS5yVzC-_rPlKoTgUfMxBe7DjAsNq0Iw3vZpLmR9ck"


class MemorySecretStore:
    def __init__(self) -> None:
        self.rows: dict[UUID, StoredSecret] = {}
        self.check_values: dict[str, bytes] = {}
        self.commits = 0
        self.fail_after_updates: int | None = None
        self._updates = 0

    async def insert(self, secret: StoredSecret) -> None:
        self.rows[secret.id] = secret

    async def get(self, secret_id: UUID) -> StoredSecret | None:
        return self.rows.get(secret_id)

    async def list_for_rotation(self, *, current_kek_id, readable_kek_ids, after, limit):
        stale = [
            row
            for row in self.rows.values()
            if row.kek_id != current_kek_id
            and row.kek_id in readable_kek_ids
            and (after is None or row.id > after)
        ]
        return sorted(stale, key=lambda row: row.id)[:limit]

    async def get_check_value(self, kek_id):
        return self.check_values.get(kek_id)

    async def add_check_value(self, kek_id, check_value):
        self.check_values.setdefault(kek_id, check_value)

    async def count_unreadable(self, *, readable_kek_ids):
        return sum(1 for row in self.rows.values() if row.kek_id not in readable_kek_ids)

    async def count_by_kek_id(self):
        counts: dict[str, int] = {}
        for row in self.rows.values():
            counts[row.kek_id] = counts.get(row.kek_id, 0) + 1
        return counts

    async def replace_ciphertext(self, secret_id, *, expected_kek_id, ciphertext, kek_id):
        if self.fail_after_updates is not None and self._updates >= self.fail_after_updates:
            raise RuntimeError("connection lost")
        self._updates += 1
        row = self.rows.get(secret_id)
        if row is None or row.kek_id != expected_kek_id:
            return False
        self.rows[secret_id] = StoredSecret(
            id=row.id,
            owner_user_id=row.owner_user_id,
            team_id=row.team_id,
            kind=row.kind,
            label=row.label,
            ciphertext=ciphertext,
            kek_id=kek_id,
        )
        return True

    async def commit(self) -> None:
        self.commits += 1


def store_factory(store: MemorySecretStore):
    @asynccontextmanager
    async def open_store():
        yield store

    return open_store


def kek_test_cipher() -> KekCipher:
    return KekCipher(kek=TEST_KEK, kek_id="test", previous={})


def register(store: MemorySecretStore, cipher: KekCipher) -> MemorySecretStore:
    """What API startup does: register the KCV of each configured kek id."""
    for kek_id in cipher.readable_kek_ids:
        store.check_values.setdefault(kek_id, cipher.check_value(kek_id))
    return store


def memory_secret_service(store: MemorySecretStore) -> IntegrationSecretService:
    cipher = kek_test_cipher()
    register(store, cipher)
    return IntegrationSecretService(store_factory=store_factory(store), cipher=cipher)


def memory_secret_resolver(store: MemorySecretStore) -> IntegrationSecretResolver:
    return IntegrationSecretResolver(store_factory=store_factory(store), cipher=kek_test_cipher())
