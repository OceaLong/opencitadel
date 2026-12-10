# ruff: noqa: F401,F811
"""P5 cassette source: only evaluation sends persist a redacted response body (RLS scoped)."""

import pytest
from sqlalchemy import text

from app.domain.execution.context_models import context_digest
from tests.app.alembic.test_execution_view_migration import isolated_database
from tests.app.application.services.test_execution_usage_postgres import fresh_f07_database
from tests.app.infrastructure.repositories.test_evaluation_budget_binding import (
    budget_binding_fixture,
)
from tests.app.infrastructure.repositories.test_evaluation_configuration_repository import (
    configurations,
)
from tests.app.infrastructure.repositories.test_evaluation_dataset_repository import datasets
from tests.app.infrastructure.repositories.test_evaluation_physical_dispatch import (
    ready_dispatch,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]

_BODY = {
    "content": "answer",
    "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}],
    "finish_reason": "tool_calls",
    "model": "m",
}
_USAGE = {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}


def _dispatch(ready):
    from app.infrastructure.execution.budget_dispatch import DurableBudgetDispatchService

    fixture, binding, request, context, model, payload, physical_policy, execution_policy, _ = ready
    service, scope, principal, _, _, _, uow = fixture
    dispatch = DurableBudgetDispatchService(
        uow_factory=uow,
        inventory=service.budgets.inventory,
        physical_policy=physical_policy,
        execution_policy=execution_policy,
    )
    return dispatch, scope, principal, binding, request, context, model, payload, uow


async def _captures(uow, dispatch, scope, run_id):
    async with uow(dispatch.authorization) as work:
        return await work.evaluation_recording.responses_for_run(scope, run_id)


async def test_only_evaluation_purpose_runs_persist_responses(ready_dispatch, monkeypatch):
    from app.infrastructure.execution.budget_dispatch import DurableBudgetDispatchService
    from app.infrastructure.external.llm.base_llm import normalize_usage

    dispatch, scope, _, binding, request, context, model, payload, uow = _dispatch(ready_dispatch)
    assert binding.purpose == "evaluation_subject"
    usage = normalize_usage(_USAGE, provider="openai")

    # Production purpose (same real settlement path): settled, never stored.
    real_evidence = DurableBudgetDispatchService._evidence

    async def production_evidence(self, work, scope, identity):
        demand, evidence = await real_evidence(self, work, scope, identity)
        return demand, {**evidence, "purpose": "production"}

    monkeypatch.setattr(DurableBudgetDispatchService, "_evidence", production_evidence)
    production = (await dispatch.before_send(scope, request, context, model, payload)).consume()
    await dispatch.after_send(scope, production, usage, model.model_name, response=_BODY)
    monkeypatch.setattr(DurableBudgetDispatchService, "_evidence", real_evidence)
    assert await _captures(uow, dispatch, scope, binding.run_id) == []

    identity = (await dispatch.before_send(scope, request, context, model, payload)).consume()
    await dispatch.after_send(scope, identity, usage, model.model_name, response=_BODY)
    # A repeated settlement stays idempotent and does not duplicate the capture.
    await dispatch.after_send(scope, identity, usage, model.model_name, response=_BODY)
    [row] = await _captures(uow, dispatch, scope, binding.run_id)
    assert row["call_identity"] == identity
    assert row["run_id"] == binding.run_id
    assert row["body"] == _BODY
    assert row["digest"] == context_digest(_BODY)
    async with uow(dispatch.authorization) as work:
        settled = await work.db_session.scalar(
            text("SELECT count(*) FROM execution_model_settlements WHERE call_identity IN (:a,:b)"),
            {"a": production, "b": identity},
        )
    assert settled == 2


async def test_rejection_and_capture_failure_never_fail_settlement(ready_dispatch, monkeypatch):
    from app.infrastructure.repositories.db_evaluation_recording_repository import (
        DBEvaluationRecordingRepository,
    )

    dispatch, scope, _, binding, request, context, model, payload, uow = _dispatch(ready_dispatch)
    rejected = (await dispatch.before_send(scope, request, context, model, payload)).consume()
    await dispatch.after_completion(
        scope, rejected, None, rejection={"status": 429, "code": "rate_limit_exceeded"}
    )
    [row] = await _captures(uow, dispatch, scope, binding.run_id)
    assert row["body"] == {"rejection": {"status": 429, "code": "rate_limit_exceeded"}}

    async def broken(self, scope, call_identity, body):
        await self.db.execute(text("SELECT 1/0"))

    monkeypatch.setattr(DBEvaluationRecordingRepository, "capture_response", broken)
    identity = (await dispatch.before_send(scope, request, context, model, payload)).consume()
    fact = await dispatch.after_send(scope, identity, _USAGE, model.model_name, response=_BODY)
    assert fact["call_identity"] == identity
    async with uow(dispatch.authorization) as work:
        assert await work.db_session.scalar(
            text("SELECT count(*) FROM execution_model_settlements WHERE call_identity=:id"),
            {"id": identity},
        )


async def test_other_team_cannot_read_response_captures(ready_dispatch, isolated_database):
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.domain.models.authorization import AuthorizationContext
    from app.domain.models.scope import OwnerScope, Principal
    from app.infrastructure.security.db_authorization import configure_session_authorization
    from core.config import load_deployment_settings

    dispatch, scope, principal, binding, request, context, model, payload, _ = _dispatch(
        ready_dispatch
    )
    identity = (await dispatch.before_send(scope, request, context, model, payload)).consume()
    await dispatch.after_send(scope, identity, _USAGE, model.model_name, response=_BODY)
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
            assert (
                await db.scalar(text("SELECT count(*) FROM evaluation_model_response_captures"))
                == 0
            )
        async with sessions() as db:
            # Positive control: the owning workspace reads its own capture.
            await configure_session_authorization(
                db, AuthorizationContext.for_principal(principal, scope=scope)
            )
            assert (
                await db.scalar(text("SELECT count(*) FROM evaluation_model_response_captures"))
                == 1
            )
            with pytest.raises(Exception, match="permission denied"):
                await db.execute(
                    text(
                        "INSERT INTO evaluation_model_response_captures(call_identity,run_id,body,digest,owner_user_id,created_by) VALUES('x',:run,'{}',:d,:u,:u)"
                    ),
                    {"run": binding.run_id, "d": "0" * 64, "u": scope.user_id},
                )
    finally:
        await engine.dispose()
