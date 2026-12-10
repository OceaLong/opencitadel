"""P4-05: Run principal / delegated grant rows, their RLS and revocation (0062)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.domain.execution.principal import DelegatedGrant, RunPrincipal, grant_id_for
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import Principal
from app.infrastructure.execution.postgres_run_principals import (
    PostgresRunPrincipalStore,
    RunGrantIntegrityError,
)
from app.infrastructure.security.db_authorization import configure_session_authorization
from core.config import load_deployment_settings
from tests.app.execution_test_support import (
    authenticated_session_factory,
    execution_admin_session,
    execution_kernel_database_uri,
)


def _rows(run_id, owner):
    principal = RunPrincipal(
        run_id=run_id,
        requester_user_id=owner,
        purpose="production",
        definition_pin_digest="unpinned",
        external_ids={"entra": "agent-1"},
    )
    grant = DelegatedGrant(
        grant_id=grant_id_for(run_id),
        run_id=run_id,
        tools=("read_file",),
        kb_versions=("kb-1@v1",),
        integrations=("mcp:jira",),
        budget={"run_tokens": 1000},
        expires_at=datetime.now(UTC).replace(microsecond=0) + timedelta(hours=1),
        issuer=owner,
    )
    return principal, grant


@pytest.mark.usefixtures("postgres_integration")
@pytest.mark.asyncio
async def test_grant_rows_are_scoped_immutable_and_revocable():
    owner, other = "p4-grant-" + uuid4().hex, "p4-grant-" + uuid4().hex
    run_id = uuid4()
    settings = load_deployment_settings()
    secret = settings.database_authorization_signing_secret
    api_engine = create_async_engine(settings.sqlalchemy_database_uri)
    api = authenticated_session_factory(api_engine, signing_secret=secret)
    kernel_engine = create_async_engine(execution_kernel_database_uri())
    kernel = authenticated_session_factory(kernel_engine, signing_secret=secret)
    principal, grant = _rows(run_id, owner)

    async def as_user(user):
        session = api()
        await configure_session_authorization(
            session, AuthorizationContext.for_principal(Principal(user_id=user))
        )
        return session

    try:
        # Admission writes both rows as the API role, in the user's scope; a
        # retry of the same admission is a no-op.
        async with await as_user(owner) as session:
            store = PostgresRunPrincipalStore(session)
            await store.create(principal, grant)
            await store.create(principal, grant)
            await session.commit()
        async with await as_user(owner) as session:
            store = PostgresRunPrincipalStore(session)
            assert await store.principal_for(run_id) == principal
            assert await store.grant_status(run_id, lock=True) == (grant, False)
        # Another workspace sees neither row and cannot revoke.
        async with await as_user(other) as session:
            store = PostgresRunPrincipalStore(session)
            assert await store.principal_for(run_id) is None
            assert await store.grant_for(run_id) is None
            assert not await store.revoke(grant.grant_id, "requested_by_user")
            await session.commit()
        # Neither runtime role may rewrite a principal or a grant's scope.
        async with await as_user(owner) as session:
            with pytest.raises(DBAPIError, match="permission denied"):
                await session.execute(
                    text("UPDATE execution_run_principals SET depth = 3 WHERE run_id = :run"),
                    {"run": run_id},
                )
        async with kernel() as session:
            await configure_session_authorization(session, AuthorizationContext.system("p4-15"))
            with pytest.raises(DBAPIError, match="permission denied"):
                await session.execute(
                    text(
                        "UPDATE execution_delegated_grants SET tools = '[\"*\"]'::jsonb"
                        " WHERE run_id = :run"
                    ),
                    {"run": run_id},
                )
        # The owner revokes; the kernel sees it under lock.
        async with await as_user(owner) as session:
            store = PostgresRunPrincipalStore(session)
            assert await store.revoke(grant.grant_id, "requested_by_user")
            assert not await store.revoke(grant.grant_id, "requested_by_user")
            await session.commit()
        async with kernel() as session:
            await configure_session_authorization(session, AuthorizationContext.system("p4-15"))
            assert await PostgresRunPrincipalStore(session).grant_status(run_id, lock=True) == (
                grant,
                True,
            )
        # A stored grant whose scope no longer matches its digest fails closed.
        async with execution_admin_session() as session:
            await session.execute(
                text(
                    "UPDATE execution_delegated_grants SET tools = '[\"*\"]'::jsonb"
                    " WHERE run_id = :run"
                ),
                {"run": run_id},
            )
            await session.commit()
        async with kernel() as session:
            await configure_session_authorization(session, AuthorizationContext.system("p4-15"))
            with pytest.raises(RunGrantIntegrityError):
                await PostgresRunPrincipalStore(session).grant_status(run_id)
    finally:
        async with execution_admin_session() as session:
            await session.execute(
                text("DELETE FROM execution_delegated_grants WHERE run_id = :run"), {"run": run_id}
            )
            await session.execute(
                text("DELETE FROM execution_run_principals WHERE run_id = :run"), {"run": run_id}
            )
            await session.commit()
        await api_engine.dispose()
        await kernel_engine.dispose()


@pytest.mark.usefixtures("postgres_integration")
@pytest.mark.asyncio
async def test_concurrent_revocations_serialise_without_deadlock():
    import asyncio

    owner = "p4-grant-" + uuid4().hex
    run_id = uuid4()
    settings = load_deployment_settings()
    api_engine = create_async_engine(settings.sqlalchemy_database_uri)
    api = authenticated_session_factory(
        api_engine, signing_secret=settings.database_authorization_signing_secret
    )
    principal, grant = _rows(run_id, owner)
    authorization = AuthorizationContext.for_principal(Principal(user_id=owner))
    try:
        async with api() as session:
            await configure_session_authorization(session, authorization)
            await PostgresRunPrincipalStore(session).create(principal, grant)
            await session.commit()
        started = asyncio.Event()

        async def revoke(hold: bool):
            # The revocation path: exclusive lock, update, commit.
            async with api() as session:
                await configure_session_authorization(session, authorization)
                store = PostgresRunPrincipalStore(session)
                found = await store.grant_for(run_id, for_update=True)
                if hold:
                    started.set()
                    await asyncio.sleep(0.3)
                else:
                    await started.wait()
                changed = await store.revoke(found.grant_id, "requested_by_user")
                await session.commit()
                return changed

        results = await asyncio.wait_for(asyncio.gather(revoke(True), revoke(False)), timeout=15)
        # Exactly one revocation applied; the other waited and found it revoked.
        assert sorted(results) == [False, True]
    finally:
        async with execution_admin_session() as session:
            await session.execute(
                text("DELETE FROM execution_delegated_grants WHERE run_id = :run"), {"run": run_id}
            )
            await session.execute(
                text("DELETE FROM execution_run_principals WHERE run_id = :run"), {"run": run_id}
            )
            await session.commit()
        await api_engine.dispose()
