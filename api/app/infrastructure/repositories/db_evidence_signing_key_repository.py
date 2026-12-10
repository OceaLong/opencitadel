"""``evidence_signing_keys`` store for ``EvidenceSigningKeyring`` (0067).

Every session runs under the key ring's own system authorization: only the
system scope writes keys, and the active key's encrypted private key is read
only through ``opencitadel_evidence_signing_private_key()`` (the API role has
no SELECT on that column). One store is one transaction; ``lock`` takes a
transaction advisory lock so concurrent replicas serialize key-ring changes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.services.evidence_signing_keyring import (
    EncryptedPrivateKey,
    SigningKeyRecord,
)
from app.domain.models.authorization import AuthorizationContext
from app.infrastructure.security.db_authorization import configure_session_authorization

_LOCK_KEY = "opencitadel:evidence_signing_keys"
_PUBLIC_COLUMNS = "key_id, algorithm, public_key, kek_id, valid_from, valid_until, retired_at"


def _record(row) -> SigningKeyRecord:
    return SigningKeyRecord(
        key_id=row.key_id,
        algorithm=row.algorithm,
        public_key=bytes(row.public_key),
        kek_id=row.kek_id,
        valid_from=row.valid_from,
        valid_until=row.valid_until,
        retired_at=row.retired_at,
    )


class DBEvidenceSigningKeyStore:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock(self) -> None:
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": _LOCK_KEY}
        )

    async def active(self) -> SigningKeyRecord | None:
        row = (
            await self._session.execute(
                text(
                    f"SELECT {_PUBLIC_COLUMNS} FROM evidence_signing_keys "
                    "WHERE retired_at IS NULL ORDER BY valid_from DESC LIMIT 1"
                )
            )
        ).one_or_none()
        return _record(row) if row is not None else None

    async def get(self, key_id: str) -> SigningKeyRecord | None:
        row = (
            await self._session.execute(
                text(f"SELECT {_PUBLIC_COLUMNS} FROM evidence_signing_keys WHERE key_id = :id"),
                {"id": key_id},
            )
        ).one_or_none()
        return _record(row) if row is not None else None

    async def active_private_key(self) -> EncryptedPrivateKey | None:
        row = (
            await self._session.execute(
                text(
                    "SELECT key_id, private_key_ciphertext, kek_id "
                    "FROM opencitadel_evidence_signing_private_key()"
                )
            )
        ).one_or_none()
        if row is None:
            return None
        return EncryptedPrivateKey(
            key_id=row.key_id, ciphertext=bytes(row.private_key_ciphertext), kek_id=row.kek_id
        )

    async def insert(
        self, record: SigningKeyRecord, *, ciphertext: bytes | None, kek_id: str | None
    ) -> None:
        await self._session.execute(
            text(
                "INSERT INTO evidence_signing_keys (key_id, algorithm, public_key, "
                "private_key_ciphertext, kek_id, valid_from) "
                "VALUES (:key_id, :algorithm, :public_key, :ciphertext, :kek_id, :valid_from)"
            ),
            {
                "key_id": record.key_id,
                "algorithm": record.algorithm,
                "public_key": record.public_key,
                "ciphertext": ciphertext,
                "kek_id": kek_id,
                "valid_from": record.valid_from,
            },
        )

    async def retire(self, key_id: str, *, at: datetime) -> None:
        await self._session.execute(
            text(
                "UPDATE evidence_signing_keys SET retired_at = :at, "
                "valid_until = GREATEST(:at, valid_from), "
                "private_key_ciphertext = NULL, kek_id = NULL "
                "WHERE key_id = :id AND retired_at IS NULL"
            ),
            {"id": key_id, "at": at},
        )

    async def replace_ciphertext(
        self, key_id: str, *, expected_kek_id: str, ciphertext: bytes, kek_id: str
    ) -> bool:
        result = await self._session.execute(
            text(
                "UPDATE evidence_signing_keys SET private_key_ciphertext = :ciphertext, "
                "kek_id = :kek_id WHERE key_id = :id AND kek_id = :expected "
                "AND retired_at IS NULL"
            ),
            {"id": key_id, "expected": expected_kek_id, "ciphertext": ciphertext, "kek_id": kek_id},
        )
        return result.rowcount == 1

    async def list_all(self) -> list[SigningKeyRecord]:
        rows = await self._session.execute(
            text(f"SELECT {_PUBLIC_COLUMNS} FROM evidence_signing_keys ORDER BY valid_from, key_id")
        )
        return [_record(row) for row in rows]

    async def commit(self) -> None:
        await self._session.commit()


def evidence_signing_key_store_factory(
    session_factory: async_sessionmaker[AsyncSession],
) -> Callable[[], AbstractAsyncContextManager[DBEvidenceSigningKeyStore]]:
    authorization = AuthorizationContext.system("evidence-signing-keyring")

    @asynccontextmanager
    async def open_store() -> AsyncIterator[DBEvidenceSigningKeyStore]:
        async with session_factory() as session:
            await configure_session_authorization(session, authorization)
            yield DBEvidenceSigningKeyStore(session)

    return open_store
