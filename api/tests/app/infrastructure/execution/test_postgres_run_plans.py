"""P3-08: ``execution_run_plans`` content-addressed store (0065run_plans)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.domain.execution.run_plan import new_plan, update_item
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import OwnerScope, Principal
from app.infrastructure.execution.postgres_run_plans import PostgresRunPlanStore
from app.infrastructure.security.db_authorization import configure_session_authorization
from core.config import load_deployment_settings
from tests.app.execution_test_support import (
    authenticated_session_factory,
    execution_kernel_database_uri,
)

ITEMS = [{"item_id": "a", "title": "Read"}, {"item_id": "b", "title": "Fix"}]


class _Work:
    """The slice of the unit of work the store uses: one authorized session."""

    def __init__(self, factory, authorization):
        self._factory, self._authorization = factory, authorization

    async def __aenter__(self):
        self.db_session = self._factory()
        await configure_session_authorization(self.db_session, self._authorization)
        return self

    async def commit(self):
        await self.db_session.commit()

    async def __aexit__(self, *_exc):
        await self.db_session.close()


def _uow(factory, authorization):
    return lambda: _Work(factory, authorization)


@pytest.mark.usefixtures("postgres_integration")
@pytest.mark.asyncio
async def test_p3_plan_store_content_addressed_idempotent():
    owner, other = "p3-plan-" + uuid4().hex, "p3-plan-" + uuid4().hex
    run_id = uuid4()
    scope = OwnerScope.personal(owner)
    settings = load_deployment_settings()
    engine = create_async_engine(execution_kernel_database_uri())
    kernel = authenticated_session_factory(
        engine, signing_secret=settings.database_authorization_signing_secret
    )
    api_engine = create_async_engine(settings.sqlalchemy_database_uri)
    api = authenticated_session_factory(
        api_engine, signing_secret=settings.database_authorization_signing_secret
    )
    store = PostgresRunPlanStore(_uow(kernel, AuthorizationContext.system("p3-23")))
    first = new_plan(run_id, ITEMS, round_index=0, previous=None)
    second = update_item(first, "a", "done", round_index=1)
    writer, rerun, retry = uuid4(), uuid4(), uuid4()
    try:
        assert await store.head(scope, run_id) is None
        # A repeated put (a re-run or retried call) is a no-op; the first
        # producer keeps the row.
        await store.put(scope, run_id, first, activity_id=writer)
        await store.put(scope, run_id, first, activity_id=retry)
        await store.put(scope, run_id, second, activity_id=rerun)
        await store.put(scope, run_id, second, activity_id=rerun)
        assert await store.for_activity(scope, run_id, writer) == first
        assert await store.for_activity(scope, run_id, rerun) == second
        assert await store.for_activity(scope, run_id, retry) is None
        assert await store.for_activity(OwnerScope.personal(other), run_id, writer) is None
        async with kernel() as session:
            await configure_session_authorization(session, AuthorizationContext.system("p3-23"))
            count = await session.scalar(
                text("SELECT count(*) FROM execution_run_plans WHERE run_id = :run"),
                {"run": run_id},
            )
        assert count == 2
        # Every version stays readable by digest; the head is the newest version.
        assert await store.get(scope, run_id, first.digest) == first
        assert await store.get(scope, run_id, second.digest) == second
        assert await store.head(scope, run_id) == second
        # Another Run or another owner never sees them.
        assert await store.get(scope, uuid4(), first.digest) is None
        assert await store.head(OwnerScope.personal(other), run_id) is None

        # API role: tenant RLS shows the owner's rows only, and it cannot write.
        visible = PostgresRunPlanStore(
            _uow(api, AuthorizationContext.for_principal(Principal(user_id=owner)))
        )
        assert await visible.head(scope, run_id) == second
        hidden = PostgresRunPlanStore(
            _uow(api, AuthorizationContext.for_principal(Principal(user_id=other)))
        )
        assert await hidden.get(scope, run_id, first.digest) is None
        with pytest.raises(Exception, match="permission denied"):
            await visible.put(
                scope, run_id, update_item(second, "b", "done", round_index=2), activity_id=uuid4()
            )

        # A digest already held by another Run or owner is never adopted.
        with pytest.raises(ValueError, match="PLAN_DIGEST_CONFLICT"):
            await store.put(scope, uuid4(), first, activity_id=uuid4())
        with pytest.raises(ValueError, match="PLAN_DIGEST_CONFLICT"):
            await store.put(OwnerScope.personal(other), run_id, first, activity_id=uuid4())

        # Rows are immutable for the kernel role too.
        async with kernel() as session:
            await configure_session_authorization(session, AuthorizationContext.system("p3-23"))
            with pytest.raises(Exception, match="permission denied"):
                await session.execute(
                    text("UPDATE execution_run_plans SET version = 9 WHERE run_id = :run"),
                    {"run": run_id},
                )
    finally:
        from tests.app.execution_test_support import execution_admin_session

        async with execution_admin_session() as session:
            await session.execute(
                text("DELETE FROM execution_run_plans WHERE run_id = :run"), {"run": run_id}
            )
            await session.commit()
        await engine.dispose()
        await api_engine.dispose()
