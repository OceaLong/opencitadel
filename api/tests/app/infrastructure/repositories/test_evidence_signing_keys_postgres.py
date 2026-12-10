"""PostgreSQL proof: one active evidence signing key, private keys unreadable by the API role."""

import asyncio
import os
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.application.security.authorization_context import authorization_scope
from app.application.services.evidence_signing_keyring import EvidenceSigningKeyring
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import OwnerScope, Principal
from app.domain.models.user import GlobalRole
from app.infrastructure.adapters.ed25519_evidence_signer import (
    Ed25519KeyAlgorithm,
    verify_ed25519,
)
from app.infrastructure.repositories.db_evidence_signing_key_repository import (
    DBEvidenceSigningKeyStore,
    evidence_signing_key_store_factory,
)
from app.infrastructure.security.db_authorization import configure_session_authorization
from app.infrastructure.security.kek_cipher import KekCipher
from core.config import load_deployment_settings
from tests.app.execution_test_support import authenticated_session_factory

pytestmark = pytest.mark.usefixtures("postgres_integration")

KEK = "E7eOJ4O16HXxk0cF6W2fkuQASAXW95bZ5KW0ZiEAGPkslFB5xpyphtFBWbGG6dpQ"
CIPHER = KekCipher(kek=KEK, kek_id="test", previous={})


def _admin_uri() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "opencitadel")
    user = os.environ.get("POSTGRES_ADMIN_USER", "postgres")
    password = os.environ["POSTGRES_ADMIN_PASSWORD"]
    return f"postgresql+asyncpg://{user}:{password}@{host}:{port}/{database}"


async def _clear() -> None:
    # Global table, no DELETE for the API role: clean up as the cluster admin.
    engine = create_async_engine(_admin_uri())
    try:
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM evidence_signing_keys"))
    finally:
        await engine.dispose()


@pytest.fixture
async def sessions():
    settings = load_deployment_settings()
    engine = create_async_engine(settings.sqlalchemy_database_uri)
    await _clear()
    try:
        yield authenticated_session_factory(
            engine, signing_secret=settings.database_authorization_signing_secret
        )
    finally:
        await _clear()
        await engine.dispose()


def _keyring(sessions) -> EvidenceSigningKeyring:
    return EvidenceSigningKeyring(
        store_factory=evidence_signing_key_store_factory(sessions),
        algorithm=Ed25519KeyAlgorithm(),
        cipher=CIPHER,
    )


def _user_store(sessions, user_id: str = "esk-user"):
    context = AuthorizationContext.for_principal(
        Principal(user_id=user_id), scope=OwnerScope.personal(user_id)
    )

    @asynccontextmanager
    async def open_store():
        async with sessions() as session:
            await configure_session_authorization(session, context)
            yield DBEvidenceSigningKeyStore(session)

    return open_store


async def test_replicas_starting_together_create_exactly_one_active_key(sessions):
    replicas = [_keyring(sessions) for _ in range(6)]

    key_ids = await asyncio.gather(*(replica.ensure_active_key() for replica in replicas))

    assert len(set(key_ids)) == 1
    async with sessions() as session:
        await configure_session_authorization(session, AuthorizationContext.system("esk-test"))
        rows = (
            await session.execute(
                text("SELECT key_id, kek_id FROM evidence_signing_keys WHERE retired_at IS NULL")
            )
        ).all()
    assert [(row.key_id, row.kek_id) for row in rows] == [(key_ids[0], "test")]
    # A restarted replica reuses the stored key (decrypted through the definer function).
    restarted = _keyring(sessions)
    assert await restarted.ensure_active_key() == key_ids[0]


async def test_api_role_cannot_read_private_key_column_and_users_cannot_reach_it(sessions):
    keyring = _keyring(sessions)
    key_id = await keyring.ensure_active_key()

    for query in (
        "SELECT private_key_ciphertext FROM evidence_signing_keys",
        "SELECT * FROM evidence_signing_keys",
    ):
        async with sessions() as session:
            await configure_session_authorization(session, AuthorizationContext.system("esk"))
            with pytest.raises(DBAPIError, match="permission denied"):
                await session.execute(text(query))

    # A user (or admin) context gets nothing from the definer function and cannot write,
    # but reads the public keys.
    async with _user_store(sessions)() as store:
        assert await store.active_private_key() is None
        assert [record.key_id for record in await store.list_all()] == [key_id]
    admin = AuthorizationContext.for_principal(
        Principal(user_id="esk-admin", global_role=GlobalRole.ADMIN),
        scope=OwnerScope.personal("esk-admin"),
    )
    async with sessions() as session:
        await configure_session_authorization(session, admin)
        assert (
            await session.execute(
                text("SELECT count(*) FROM opencitadel_evidence_signing_private_key()")
            )
        ).scalar_one() == 0
        # Writes are system-only: an admin UPDATE matches no row.
        result = await session.execute(
            text(
                "UPDATE evidence_signing_keys SET retired_at = now(), valid_until = now(), "
                "private_key_ciphertext = NULL, kek_id = NULL"
            )
        )
        assert result.rowcount == 0
    async with sessions() as session:
        await configure_session_authorization(session, admin)
        with pytest.raises(DBAPIError, match="row-level security"):
            await session.execute(
                text(
                    "INSERT INTO evidence_signing_keys (key_id, algorithm, public_key) "
                    "VALUES ('rogue', 'ed25519', :pk)"
                ),
                {"pk": b"\x05" * 32},
            )
    assert await keyring.ensure_active_key() == key_id


async def test_rotation_retires_and_erases_old_private_key_but_keeps_it_verifiable(sessions):
    keyring = _keyring(sessions)
    old_id = await keyring.ensure_active_key()
    old_signature = (await keyring.active_signer()).sign(b"manifest")

    with authorization_scope(AuthorizationContext.system("esk-rotation")):
        new_id = await keyring.rotate("test rotation")

    keys = {key["key_id"]: key for key in await keyring.public_keys()}
    assert set(keys) == {old_id, new_id}
    assert keys[old_id]["retired_at"] is not None
    assert keys[new_id]["retired_at"] is None
    async with _user_store(sessions)() as store:
        old = await store.get(old_id)
    assert old.kek_id is None
    assert verify_ed25519(
        public_key=old.public_key, payload=b"manifest", signature_hex=old_signature
    )
    # Another replica follows the rotation.
    assert (await _keyring(sessions).active_signer()).key_id == new_id
