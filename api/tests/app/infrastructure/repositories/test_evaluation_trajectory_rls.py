# ruff: noqa: F811
"""P5-A16: trajectories and cassettes are owner-scoped content-addressed facts (RLS)."""

from uuid import uuid4

import pytest
from sqlalchemy import text

from tests.app.alembic.test_execution_view_migration import isolated_database  # noqa: F401
from tests.app.application.services.test_execution_usage_postgres import (
    fresh_f07_database,  # noqa: F401
)
from tests.app.infrastructure.repositories.test_evaluation_dataset_repository import (
    datasets,  # noqa: F401
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]


def _evidence(run_id):
    from app.domain.evaluation.cassette import CassetteEntry, CassetteResponse, ModelCassette
    from app.domain.evaluation.trajectory import Trajectory, TrajectoryStep

    trajectory = Trajectory(
        run_id=run_id,
        steps=(TrajectoryStep(ordinal=0, kind="model_call", logical_identity="m0", round_index=0),),
    )
    cassette = ModelCassette(
        run_id=run_id,
        entries=(
            CassetteEntry(
                ordinal=0,
                logical_identity="m0",
                attempt=0,
                fallback_ordinal=1,
                native_payload_digest="a" * 64,
                provider="openai",
                request_model="m",
                response=CassetteResponse(content="hi", finish_reason="stop"),
            ),
        ),
    )
    return trajectory, cassette


async def test_other_team_denied_on_trajectory_and_cassette(datasets, isolated_database):
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.domain.models.authorization import AuthorizationContext
    from app.domain.models.scope import OwnerScope, Principal
    from app.infrastructure.security.db_authorization import configure_session_authorization
    from core.config import load_deployment_settings

    ds, scope, principal, _, _ = datasets
    auth = AuthorizationContext.for_principal(principal, scope=scope)
    run_id, job_id = uuid4(), uuid4()
    trajectory, cassette = _evidence(run_id)
    async with ds.uow_factory(auth) as work:
        repo = work.evaluation_recording
        trajectory_id, trajectory_digest = await repo.publish_trajectory(scope, trajectory, job_id)
        cassette_id, cassette_digest = await repo.publish_cassette(scope, cassette, job_id)
        # Content-addressed: publishing the same object again reuses its row.
        assert await repo.publish_trajectory(scope, trajectory, uuid4()) == (
            trajectory_id,
            trajectory_digest,
        )
        await work.commit()
    async with ds.uow_factory(auth) as work:
        repo = work.evaluation_recording
        assert await repo.trajectory(scope, trajectory_id) == trajectory
        assert await repo.cassette(scope, cassette_id) == cassette
        assert await repo.cassette_by_digest(scope, cassette_digest) == cassette

    admin, _ = isolated_database
    settings = load_deployment_settings()
    engine = create_async_engine(
        make_url(settings.sqlalchemy_database_uri).set(
            drivername="postgresql+asyncpg", database=admin.url.database
        )
    )
    sessions = async_sessionmaker(
        engine,
        info={
            "database_authorization_signing_secret": settings.database_authorization_signing_secret
        },
    )
    intruder = Principal(user_id="intruder", team_roles={"other-team": "member"})
    try:
        async with sessions() as db:
            assert not await db.scalar(
                text("SELECT rolbypassrls FROM pg_roles WHERE rolname=current_user")
            )
            await configure_session_authorization(
                db,
                AuthorizationContext.for_principal(
                    intruder, scope=OwnerScope.team("intruder", "other-team")
                ),
            )
            assert await db.scalar(text("SELECT count(*) FROM evaluation_trajectories")) == 0
            assert await db.scalar(text("SELECT count(*) FROM evaluation_model_cassettes")) == 0
        async with sessions() as db:
            await configure_session_authorization(db, auth)
            # Positive control: the owning workspace sees exactly its rows.
            assert await db.scalar(text("SELECT count(*) FROM evaluation_trajectories")) == 1
            assert await db.scalar(text("SELECT count(*) FROM evaluation_model_cassettes")) == 1
            with pytest.raises(Exception, match=r"permission denied|immutable recording fact"):
                await db.execute(text("UPDATE evaluation_model_cassettes SET entry_count=0"))
    finally:
        await engine.dispose()
