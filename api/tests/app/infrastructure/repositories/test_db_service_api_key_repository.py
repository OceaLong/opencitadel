"""Real PostgreSQL proof for service API key expiry (F16a).

Exercises ``DBServiceApiKeyRepository.get_by_hash`` against a live Postgres to
prove the authentication lookup rejects expired keys (``expires_at`` in the
past) while still honouring never-expiring keys (``expires_at IS NULL``) and
future expiry, alongside the pre-existing revocation filter.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import create_async_engine

from app.domain.models.authorization import AuthorizationContext
from app.domain.models.service_api_key import ServiceApiKey
from app.infrastructure.models.user import UserORM
from app.infrastructure.repositories.db_service_api_key_repository import (
    DBServiceApiKeyRepository,
)
from app.infrastructure.security.db_authorization import configure_session_authorization
from core.config import load_deployment_settings
from tests.app.execution_test_support import authenticated_session_factory


@pytest.mark.asyncio
@pytest.mark.usefixtures("postgres_integration")
async def test_get_by_hash_filters_expired_and_revoked_keys() -> None:
    settings = load_deployment_settings()
    engine = create_async_engine(settings.sqlalchemy_database_uri)
    session_factory = authenticated_session_factory(engine, signing_secret=settings.session_secret)

    owner_id = f"apikey-user-{uuid.uuid4()}"
    now = datetime.now(UTC)

    def _key(suffix: str, *, expires_at=None, revoked_at=None) -> ServiceApiKey:
        return ServiceApiKey(
            id=f"{owner_id}-{suffix}",
            owner_user_id=owner_id,
            name=f"key-{suffix}",
            key_hash=f"hash-{owner_id}-{suffix}",
            prefix="oc_test",
            expires_at=expires_at,
            revoked_at=revoked_at,
        )

    never = _key("never")
    future = _key("future", expires_at=now + timedelta(hours=1))
    expired = _key("expired", expires_at=now - timedelta(hours=1))
    revoked = _key("revoked", revoked_at=now - timedelta(minutes=5))

    try:
        async with session_factory() as setup:
            await configure_session_authorization(
                setup, AuthorizationContext.system("apikey-setup")
            )
            await setup.execute(
                insert(UserORM).values(
                    id=owner_id, email=f"{owner_id}@test.local", username=owner_id
                )
            )
            repo = DBServiceApiKeyRepository(setup)
            for key in (never, future, expired, revoked):
                await repo.save(key)
            await setup.commit()

        async with session_factory() as read:
            await configure_session_authorization(read, AuthorizationContext.system("apikey-read"))
            repo = DBServiceApiKeyRepository(read)

            assert (await repo.get_by_hash(never.key_hash)) is not None
            assert (await repo.get_by_hash(future.key_hash)) is not None
            # Expired keys are treated as invalid for authentication.
            assert (await repo.get_by_hash(expired.key_hash)) is None
            # Pre-existing revocation filter still holds.
            assert (await repo.get_by_hash(revoked.key_hash)) is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("postgres_integration")
async def test_scopes_round_trip_under_the_owner_and_stay_owner_private() -> None:
    """P4-06: a key's scopes persist with it and follow the key's owner-only RLS."""
    from sqlalchemy import func, select
    from sqlalchemy import text as sa_text

    from app.domain.models.scope import Principal
    from app.infrastructure.models.service_api_key import ServiceApiKeyScopeORM

    settings = load_deployment_settings()
    engine = create_async_engine(settings.sqlalchemy_database_uri)
    session_factory = authenticated_session_factory(engine, signing_secret=settings.session_secret)
    owner_id = f"apikey-scope-user-{uuid.uuid4()}"
    other_id = f"apikey-scope-other-{uuid.uuid4()}"
    key = ServiceApiKey(
        id=f"{owner_id}-k",
        owner_user_id=owner_id,
        name="scoped",
        key_hash=f"hash-{owner_id}",
        prefix="oc_test",
        scopes=("a2a:invoke", "runs:read"),
    )

    def _as(user_id: str) -> AuthorizationContext:
        return AuthorizationContext.for_principal(Principal(user_id=user_id))

    try:
        async with session_factory() as setup:
            await configure_session_authorization(setup, AuthorizationContext.system("setup"))
            for user_id in (owner_id, other_id):
                await setup.execute(
                    insert(UserORM).values(
                        id=user_id, email=f"{user_id}@test.local", username=user_id
                    )
                )
            await setup.commit()
        async with session_factory() as write:
            await configure_session_authorization(write, _as(owner_id))
            await DBServiceApiKeyRepository(write).save(key)
            await write.commit()

        async with session_factory() as read:
            await configure_session_authorization(read, _as(owner_id))
            (listed,) = await DBServiceApiKeyRepository(read).list_for_user(owner_id)
            assert listed.scopes == ("a2a:invoke", "runs:read")
            assert listed.legacy_full is False
            assert listed.team_id is None
        async with session_factory() as read:
            await configure_session_authorization(read, AuthorizationContext.system("auth"))
            found = await DBServiceApiKeyRepository(read).get_by_hash(key.key_hash)
            assert found is not None
            assert found.allows("a2a:invoke")
            assert not found.allows("approvals:decide")
        # The A2A tasks the key started (an a2a:invoke-only key reads only these).
        session_id = f"{owner_id}-session"
        async with session_factory() as setup:
            await configure_session_authorization(setup, AuthorizationContext.system("setup"))
            await setup.execute(
                sa_text("INSERT INTO sessions (id, owner_user_id) VALUES (:id, :owner)"),
                {"id": session_id, "owner": owner_id},
            )
            await setup.commit()
        async with session_factory() as write:
            await configure_session_authorization(write, _as(owner_id))
            repo = DBServiceApiKeyRepository(write)
            await repo.record_task(key.id, session_id)
            await repo.record_task(key.id, session_id)  # idempotent
            await write.commit()
        async with session_factory() as read:
            await configure_session_authorization(read, _as(owner_id))
            repo = DBServiceApiKeyRepository(read)
            assert await repo.started_task(key.id, session_id)
            assert not await repo.started_task(key.id, f"{owner_id}-other")
        async with session_factory() as read:
            await configure_session_authorization(read, _as(other_id))
            assert not await DBServiceApiKeyRepository(read).started_task(key.id, session_id)
        async with session_factory() as read:
            await configure_session_authorization(read, _as(other_id))
            count = await read.scalar(
                select(func.count())
                .select_from(ServiceApiKeyScopeORM)
                .where(ServiceApiKeyScopeORM.key_id == key.id)
            )
            assert count == 0
    finally:
        await engine.dispose()
