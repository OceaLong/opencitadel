"""PostgreSQL proof: one KEK rotator cluster-wide, resumable, honest about locked rows.

Uses the same kek ids and keys as ``test_integration_secrets_rls_postgres``
(``test`` -> ``test-2``) so the shared test database keeps one key check
value per id.
"""

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.application.security.authorization_context import authorization_scope
from app.application.services.integration_secret_service import IntegrationSecretService
from app.application.services.kek_rotation_service import KekRotationService
from app.domain.errors import AppException
from app.domain.models.authorization import AuthorizationContext
from app.infrastructure.repositories.db_integration_secret_repository import (
    DBIntegrationSecretRepository,
)
from app.infrastructure.repositories.db_kek_rotation_lock import PostgresKekRotationLock
from app.infrastructure.security.db_authorization import configure_session_authorization
from app.infrastructure.security.kek_cipher import KekCipher
from core.config import load_deployment_settings
from tests.app.execution_test_support import authenticated_session_factory
from tests.app.infrastructure.security.test_integration_secrets_rls_postgres import (
    FIRST_KEK,
    SECOND_KEK,
)

pytestmark = pytest.mark.usefixtures("postgres_integration")

SYSTEM = AuthorizationContext.system("kek-rotation-pg-test")
OLD_CIPHER = KekCipher(kek=FIRST_KEK, kek_id="test", previous={})
NEW_CIPHER = KekCipher(kek=SECOND_KEK, kek_id="test-2", previous={"test": FIRST_KEK})


def _secret() -> str:
    return load_deployment_settings().database_authorization_signing_secret


@pytest.fixture
async def sessions():
    engine = create_async_engine(load_deployment_settings().sqlalchemy_database_uri)
    try:
        yield authenticated_session_factory(engine, signing_secret=_secret())
    finally:
        await engine.dispose()


def _store_factory(sessions):
    @asynccontextmanager
    async def open_store():
        async with sessions() as session:
            await configure_session_authorization(session, SYSTEM, signing_secret=_secret())
            yield DBIntegrationSecretRepository(session)

    return open_store


def _secrets(sessions, cipher) -> IntegrationSecretService:
    return IntegrationSecretService(store_factory=_store_factory(sessions), cipher=cipher)


@pytest.fixture
async def seeded(sessions):
    """Global (no tenant) secrets under ``test``; deleted afterwards."""
    old = _secrets(sessions, OLD_CIPHER)
    await old.verify_keys()
    marker = uuid4().hex[:8]
    ids = []
    for index in range(12):
        ref = await old.store(
            scope=None, kind="mcp_env", label=f"env.KR_{marker}_{index}", plaintext=f"v{index}"
        )
        ids.append(ref.removeprefix("secret://"))
    await _secrets(sessions, NEW_CIPHER).verify_keys()
    try:
        yield ids
    finally:
        async with sessions() as session:
            await configure_session_authorization(session, SYSTEM, signing_secret=_secret())
            await session.execute(
                text("DELETE FROM integration_secrets WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": ids},
            )
            await session.commit()


async def _kek_ids(sessions, ids) -> list[str]:
    async with sessions() as session:
        await configure_session_authorization(session, SYSTEM, signing_secret=_secret())
        rows = await session.execute(
            text("SELECT kek_id FROM integration_secrets WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": ids},
        )
        return [row.kek_id for row in rows]


def _service(sessions) -> KekRotationService:
    return KekRotationService(
        integration_secrets=_secrets(sessions, NEW_CIPHER),
        signing_keys=None,
        lock=PostgresKekRotationLock(sessions),
    )


async def test_a_held_lock_refuses_a_second_rotator_and_reports_running(sessions, seeded):
    service = _service(sessions)
    lock = PostgresKekRotationLock(sessions)
    async with lock.hold() as acquired:
        assert acquired
        # Another process (session) cannot take it; status shows it running.
        async with PostgresKekRotationLock(sessions).hold() as second:
            assert second is False
        assert (await service.usage()).running is True
        with pytest.raises(AppException) as refused:
            await service.rotate(confirm_kek_id="test-2")
        assert refused.value.data["code"] == "KEK_ROTATION_IN_PROGRESS"
        assert set(await _kek_ids(sessions, seeded)) == {"test"}
    # Released with its transaction.
    assert (await service.usage()).running is False
    outcome = await service.rotate(confirm_kek_id="test-2", batch_size=5)
    assert outcome.integration_secrets_rotated >= len(seeded)
    assert set(await _kek_ids(sessions, seeded)) == {"test-2"}
    assert "test" not in outcome.usage.remaining_by_kek_id


async def test_concurrent_rotations_rewrite_each_row_once(sessions, seeded):
    async with sessions() as session:
        await configure_session_authorization(session, SYSTEM, signing_secret=_secret())
        stale = await session.scalar(
            text("SELECT count(*) FROM integration_secrets WHERE kek_id = 'test'")
        )
    results = await asyncio.gather(
        *(_service(sessions).rotate(confirm_kek_id="test-2", batch_size=3) for _ in range(4)),
        return_exceptions=True,
    )
    done = [result for result in results if not isinstance(result, BaseException)]
    refused = [result for result in results if isinstance(result, BaseException)]
    assert done, results
    assert all(
        isinstance(error, AppException) and error.data["code"] == "KEK_ROTATION_IN_PROGRESS"
        for error in refused
    ), refused
    assert sum(outcome.integration_secrets_rotated for outcome in done) == stale
    assert set(await _kek_ids(sessions, seeded)) == {"test-2"}


async def test_row_held_by_another_transaction_keeps_the_run_incomplete(sessions, seeded):
    service = _service(sessions)
    async with sessions() as holder:
        await configure_session_authorization(holder, SYSTEM, signing_secret=_secret())
        await holder.execute(
            text("SELECT id FROM integration_secrets WHERE id = CAST(:id AS uuid) FOR UPDATE"),
            {"id": seeded[0]},
        )
        partial = await service.rotate(confirm_kek_id="test-2", batch_size=4)
        assert not partial.complete
        assert partial.usage.remaining_by_kek_id.get("test", 0) >= 1
        await holder.rollback()
    # Resumed by the next call once the row is free.
    done = await service.rotate(confirm_kek_id="test-2")
    assert set(await _kek_ids(sessions, seeded)) == {"test-2"}
    assert "test" not in done.usage.remaining_by_kek_id
    with authorization_scope(SYSTEM):
        assert (await _secrets(sessions, NEW_CIPHER).kek_usage()).get("test", 0) == 0


async def test_partial_run_is_resumed_by_the_next_call(sessions, seeded):
    service = _service(sessions)
    first = await service.rotate(confirm_kek_id="test-2", batch_size=2, max_rows=5)
    assert first.integration_secrets_rotated == 5
    assert not first.complete
    await service.rotate(confirm_kek_id="test-2", batch_size=2)
    assert set(await _kek_ids(sessions, seeded)) == {"test-2"}


async def test_lock_holder_is_never_idle_in_transaction(sessions):
    # A session-level lock on an autocommit connection: an
    # idle_in_transaction_session_timeout cannot end it mid-rotation.
    query = text(
        "SELECT a.state FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
        "WHERE l.locktype = 'advisory' AND l.granted "
        "AND l.objid = (hashtextextended('opencitadel:kek-rotation', 0) & 4294967295)::oid"
    )
    async with PostgresKekRotationLock(sessions).hold() as acquired:
        assert acquired
        async with sessions() as session:
            states = list((await session.execute(query)).scalars())
        assert states == ["idle"]
    async with sessions() as session:
        assert list((await session.execute(query)).scalars()) == []
