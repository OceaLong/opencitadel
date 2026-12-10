"""P3-06: ``execution_tool_exposure`` projection and its scoped read (0061)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import create_async_engine

from app.application.execution import activity_types
from app.domain.execution.events import StoredEvent
from app.domain.execution.run import RunState
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import Principal
from app.infrastructure.execution.models import ExecutionToolExposureORM
from app.infrastructure.execution.postgres_formal_projector import PostgresFormalProjector
from app.infrastructure.execution.postgres_tool_exposure import (
    project_tool_exposure,
    read_tool_exposure,
)
from app.infrastructure.security.db_authorization import configure_session_authorization
from core.config import load_deployment_settings
from tests.app.execution_test_support import (
    authenticated_session_factory,
    execution_kernel_database_uri,
)

EXPOSURE = {
    "round": 0,
    "reason": "threshold",
    "core": ["ask_user", "tool_search"],
    "deferred_hit": [],
    "deferred_catalog": [{"name": "mcp_mail_send", "description": "Send an email"}],
}


def _event(event_type, public_payload, *, run_id, owner="user-1", position=5):
    return StoredEvent(
        position=position,
        event_id=uuid4(),
        stream_type="run",
        stream_id=str(run_id),
        stream_version=position,
        event_type=event_type,
        event_schema_version=1,
        public_payload=public_payload,
        internal_payload={},
        secret_ref=None,
        owner_user_id=owner,
        team_id=None,
        correlation_id=uuid4(),
        causation_id=None,
        occurred_at=datetime(2026, 12, 2, tzinfo=UTC),
        prev_hash="0" * 64,
        event_hash="1" * 64,
    )


def _completed(run_id, activity_id, exposure, **kwargs):
    return _event(
        "ActivityCompleted",
        {
            "activity_id": str(activity_id),
            "generation": 0,
            "public_data": {
                "exposure": exposure,
                "kind": "context",
                "context": {"stage": "prepare"},
            },
        },
        run_id=run_id,
        **kwargs,
    )


class _Session:
    def __init__(self, existing=None):
        self.statements, self.existing = [], existing

    async def execute(self, statement):
        self.statements.append(statement)

    async def get(self, *_args, **_kwargs):
        return self.existing


def _params(statement):
    return statement.compile(dialect=postgresql.dialect()).params


@pytest.mark.asyncio
async def test_p3_core_and_search_rows_from_their_events():
    run_id = uuid4()
    session = _Session()
    await project_tool_exposure(session, _completed(run_id, uuid4(), EXPOSURE), run_id)
    await project_tool_exposure(
        session,
        _event(
            "ToolExposureChanged",
            {"round_index": 1, "tool_names": ["mcp_mail_send"], "exposed_total": 1},
            run_id=run_id,
        ),
        run_id,
    )
    # Neither a context preparation without a plan nor any other event writes.
    await project_tool_exposure(session, _completed(run_id, uuid4(), None), run_id)
    await project_tool_exposure(session, _event("RunStarted", {}, run_id=run_id), run_id)
    core, search = (_params(statement) for statement in session.statements)
    assert {key: value for key, value in core.items() if key.startswith("tool_name")} == {
        "tool_name_m0": "ask_user",
        "tool_name_m1": "tool_search",
    }
    assert (core["source_m0"], core["round_index_m0"]) == ("core", 0)
    assert (core["owner_user_id_m0"], core["team_id_m0"]) == ("user-1", None)
    assert (search["tool_name_m0"], search["source_m0"], search["round_index_m0"]) == (
        "mcp_mail_send",
        "search",
        1,
    )
    assert "ON CONFLICT (run_id, tool_name) DO NOTHING" in str(
        session.statements[0].compile(dialect=postgresql.dialect())
    )


@pytest.mark.asyncio
async def test_p3_activity_projection_keeps_the_published_plan():
    run_id, activity_id = uuid4(), uuid4()
    existing = SimpleNamespace(
        activity_type=activity_types.CONTEXT_PREPARE,
        created_at=datetime(2026, 12, 2, tzinfo=UTC),
        attempt=1,
        started_at=None,
        invocation_id=None,
    )
    session = _Session(existing)
    projector = PostgresFormalProjector.__new__(PostgresFormalProjector)
    state = RunState(run_id=run_id, source_entity_type="session", source_entity_id="s")
    await projector._project_activity(session, _completed(run_id, activity_id, EXPOSURE), state)
    (statement,) = session.statements
    assert _params(statement)["state"]["exposure"] == EXPOSURE


@pytest.mark.usefixtures("postgres_integration")
@pytest.mark.asyncio
async def test_p3_projection_round_trip_is_idempotent_and_scoped():
    from app.infrastructure.execution.models import ExecutionActivityProjectionORM

    owner, other = "p3-tools-" + uuid4().hex, "p3-tools-" + uuid4().hex
    run_id, activity_id = uuid4(), uuid4()
    settings = load_deployment_settings()
    engine = create_async_engine(execution_kernel_database_uri())
    kernel = authenticated_session_factory(
        engine, signing_secret=settings.database_authorization_signing_secret
    )
    api_engine = create_async_engine(settings.sqlalchemy_database_uri)
    api = authenticated_session_factory(
        api_engine, signing_secret=settings.database_authorization_signing_secret
    )
    events = [
        _completed(run_id, activity_id, EXPOSURE, owner=owner),
        _event(
            "ToolExposureChanged",
            {"round_index": 1, "tool_names": ["mcp_mail_send"], "exposed_total": 1},
            run_id=run_id,
            owner=owner,
        ),
    ]
    try:
        async with kernel() as session:
            await configure_session_authorization(session, AuthorizationContext.system("p3-19"))
            # Replaying the same events (rebuild) adds nothing.
            for event in (*events, *events):
                await project_tool_exposure(session, event, run_id)
            now = datetime.now(UTC)
            session.add(
                ExecutionActivityProjectionORM(
                    activity_id=activity_id,
                    run_id=run_id,
                    activity_type=activity_types.CONTEXT_PREPARE,
                    status="succeeded",
                    owner_user_id=owner,
                    stream_version=5,
                    last_event_position=5,
                    state={"status": "succeeded", "exposure": EXPOSURE},
                    state_hash="0" * 64,
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.commit()
            await configure_session_authorization(session, AuthorizationContext.system("p3-19"))
            assert (
                len(
                    (
                        await session.execute(
                            select(ExecutionToolExposureORM).where(
                                ExecutionToolExposureORM.run_id == run_id
                            )
                        )
                    ).all()
                )
                == 3
            )

        async def read(principal):
            async with api() as session:
                await configure_session_authorization(
                    session, AuthorizationContext.for_principal(Principal(user_id=principal))
                )
                return await read_tool_exposure(session, run_id)

        assert await read(owner) == {
            "rows": [
                ("ask_user", "core", 0),
                ("tool_search", "core", 0),
                ("mcp_mail_send", "search", 1),
            ],
            "plan": EXPOSURE,
        }
        assert await read(other) == {"rows": [], "plan": None}
    finally:
        async with kernel() as session:
            await configure_session_authorization(session, AuthorizationContext.system("p3-19"))
            from sqlalchemy import delete

            await session.execute(
                delete(ExecutionToolExposureORM).where(ExecutionToolExposureORM.run_id == run_id)
            )
            await session.execute(
                delete(ExecutionActivityProjectionORM).where(
                    ExecutionActivityProjectionORM.activity_id == activity_id
                )
            )
            await session.commit()
        await engine.dispose()
        await api_engine.dispose()
