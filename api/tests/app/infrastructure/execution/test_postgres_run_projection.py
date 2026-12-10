from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.infrastructure.execution.postgres_run_projection import PostgresRunProjection
from tests.app.alembic.test_execution_view_migration import isolated_database  # noqa: F401
from tests.app.execution_database_fixture import (
    isolated_execution_database as _db_schema,  # noqa: F401
)


class _ScalarRows:
    def all(self) -> list[object]:
        return []


class _Session:
    def __init__(self) -> None:
        self.statements: list[object] = []

    async def scalars(self, statement: object) -> _ScalarRows:
        self.statements.append(statement)
        return _ScalarRows()


class _SessionContext:
    def __init__(self, session: _Session) -> None:
        self._session = session

    async def __aenter__(self) -> _Session:
        return self._session

    async def __aexit__(self, *args: object) -> bool:
        return False


@pytest.mark.asyncio
async def test_source_governance_allows_auditor_cross_owner_query(monkeypatch) -> None:
    session = _Session()
    configure_authorization = AsyncMock()
    monkeypatch.setattr(
        "app.infrastructure.execution.postgres_run_projection.configure_session_authorization",
        configure_authorization,
    )
    projection = PostgresRunProjection(
        session_factory=lambda: _SessionContext(session),  # type: ignore[arg-type]
        authorization=None,
    )

    result = await projection.source_governance(
        source_entity_type="session",
        source_entity_id="session-1",
        owner_scope=None,
    )

    assert result == {
        "chain": {"verified": True, "checked_runs": 0, "checked_entries": 0},
        "runs": [],
        "approvals": [],
        "activities": [],
    }
    assert len(session.statements) == 1
    configure_authorization.assert_awaited_once_with(session, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_db_schema")
async def test_p3_batch_projection_round_trip_against_postgres() -> None:
    """Batch request/decide/expire through the real projector, view observer and notifier."""
    from uuid import uuid4

    from sqlalchemy import select, text
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.domain.execution.events import NewEvent
    from app.domain.execution.store import StreamRef
    from app.domain.models.authorization import AuthorizationContext
    from app.domain.models.scope import OwnerScope
    from app.infrastructure.execution.postgres_event_store import PostgresEventStore
    from app.infrastructure.execution.postgres_formal_projector import (
        PostgresApprovalNotifier,
        PostgresFormalProjector,
    )
    from app.infrastructure.models.notification import NotificationModel
    from app.infrastructure.security.db_authorization import configure_session_authorization
    from core.config import load_deployment_settings
    from tests.app.domain.execution.test_approval_batch_aggregate import (
        BATCH_ID,
        FIVE,
        _approval,
        _decide,
        _digest,
        _expire_batch,
        after,
        declare_round_batch,
    )
    from tests.app.execution_test_support import (
        authenticated_session_factory,
        execution_kernel_database_uri,
    )
    from tests.app.infrastructure.execution.test_approval_closed_loop import (
        _cleanup,
        _context,
        _dispatch_notices,
        _seed_user,
    )

    base = declare_round_batch(**FIVE)
    requested = len(base[1])
    decided_state = after(base, _decide(1, "declined_with_feedback", feedback="use another path"))
    decided = len(base[1])
    after((decided_state, base[1]), _expire_batch())
    events = base[1]
    assert events[-1].event_type == "RunCancelled"
    owner = f"p3-batch-{uuid4()}"
    scope = OwnerScope.personal(owner)
    run_id = uuid4()
    stream = StreamRef(stream_type="run", stream_id=str(run_id))
    engine = create_async_engine(execution_kernel_database_uri())
    factory = authenticated_session_factory(
        engine, signing_secret=load_deployment_settings().session_secret
    )
    projection = PostgresRunProjection(
        session_factory=factory, authorization=AuthorizationContext.system("p3-batch-reader")
    )
    projector = PostgresFormalProjector(
        session_factory=factory, authorization=AuthorizationContext.system("p3-batch-projector")
    )

    async def append_and_project(start: int, stop: int) -> None:
        async with factory() as session:
            await configure_session_authorization(
                session, AuthorizationContext.system("p3-batch-append")
            )
            await PostgresEventStore(session).append(
                stream,
                start,
                tuple(
                    NewEvent(
                        event_type=item.event_type,
                        event_schema_version=item.event_schema_version,
                        public_payload=item.public_payload,
                        internal_payload=item.internal_payload,
                    )
                    for item in events[start:stop]
                ),
                _context(owner),
            )
            await session.commit()
        await projector.run_once(scope, limit=100)

    async def waiting_notifications() -> dict[str, bool]:
        async with factory() as session:
            await configure_session_authorization(
                session, AuthorizationContext.system("p3-batch-verify")
            )
            rows = (
                await session.scalars(
                    select(NotificationModel).where(
                        NotificationModel.user_id == owner,
                        NotificationModel.type == "approval_waiting",
                    )
                )
            ).all()
        return {row.approval_id: row.read for row in rows}

    try:
        await _seed_user(owner)
        # 1. Batch request: one row and one approval_waiting notification per subject.
        await append_and_project(0, requested)
        await _dispatch_notices(
            factory,
            PostgresApprovalNotifier(
                session_factory=factory,
                authorization=AuthorizationContext.system("p3-batch-notifier"),
            ),
        )
        assert await waiting_notifications() == {str(_approval(i)): False for i in range(3)}

        # 2. Declining one item settles only that item and its notification.
        await append_and_project(requested, decided)
        assert await waiting_notifications() == {
            str(_approval(0)): False,
            str(_approval(1)): True,
            str(_approval(2)): False,
        }
        pending = await projection.pending_approvals_for_batch(batch_id=BATCH_ID, owner_scope=scope)
        assert [entry.approval_id for entry in pending] == [_approval(0), _approval(2)]
        assert [entry.subject_digest for entry in pending] == [_digest(0), _digest(2)]
        assert {entry.batch_id for entry in pending} == {BATCH_ID}
        assert pending[0].invocation_id == UUID("70000000-0000-0000-0000-000000000000")
        assert pending[0].lineage == {
            "root_run_id": str(run_id),
            "parent_run_id": None,
            "delegation_id": None,
        }
        inbox = await projection.list_approvals(
            owner_scope=scope, status="declined_with_feedback", limit=10, offset=0
        )
        assert [(entry.approval_id, entry.decision) for entry in inbox] == [
            (_approval(1), "declined_with_feedback")
        ]
        assert inbox[0].subject_digest == _digest(1)
        assert (
            await projection.run_id_for_pending_approval(
                approval_id=_approval(0), owner_scope=scope
            )
            == run_id
        )
        async with factory() as session:
            await configure_session_authorization(
                session, AuthorizationContext.system("p3-batch-verify")
            )
            count = await session.scalar(
                text(
                    "SELECT pending_approval_count FROM execution_run_projection "
                    "WHERE run_id = :run"
                ),
                {"run": run_id},
            )
            # The execution view journal recorded one approval fact per subject.
            observed = await session.scalar(
                text(
                    "SELECT o.public_payload FROM execution_view_observations o "
                    "JOIN execution_events e ON e.event_id::text = o.source_identity "
                    "WHERE e.stream_id = :run AND e.event_type = 'ApprovalBatchRequested'"
                ),
                {"run": str(run_id)},
            )
        assert count == 2
        assert [
            (fact["id"], fact["patch"]["status"])
            for fact in observed["facts"]
            if fact["kind"] == "approval"
        ] == [(str(_approval(i)), "waiting") for i in range(3)]

        # 3. Batch expiry settles every remaining item and its notification.
        await append_and_project(decided, len(events))
        assert set((await waiting_notifications()).values()) == {True}
        assert not await projection.pending_approvals_for_batch(
            batch_id=BATCH_ID, owner_scope=scope
        )
        expired = await projection.list_approvals(
            owner_scope=scope, status="expired", limit=10, offset=0
        )
        assert {entry.approval_id for entry in expired} == {_approval(0), _approval(2)}
    finally:
        await engine.dispose()
        await _cleanup([owner])
