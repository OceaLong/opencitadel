# ruff: noqa: F811
"""Judge cassette: built from the Judge Run like a subject cassette, bound to its subject input."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from tests.app.alembic.test_execution_view_migration import isolated_database  # noqa: F401
from tests.app.application.evaluation.test_trajectory_recording import _subject_run
from tests.app.application.services.test_execution_usage_postgres import (
    fresh_f07_database,  # noqa: F401
)
from tests.app.infrastructure.repositories.test_evaluation_dataset_repository import (
    datasets,  # noqa: F401
)

_SUBJECT = {"content": "subject answer", "tool_calls": []}


def _kernel_uow(engine):
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.infrastructure.repositories.db_uow import DBUnitOfWork
    from app.infrastructure.security.api_key_cipher import ApiKeyCipher
    from core.config import load_deployment_settings
    from tests.app.execution_test_support import execution_kernel_database_uri

    kernel = create_async_engine(
        make_url(execution_kernel_database_uri()).set(database=engine.url.database)
    )
    secret = load_deployment_settings().database_authorization_signing_secret

    def factory(authorization=None):
        return DBUnitOfWork(
            async_sessionmaker(
                kernel,
                expire_on_commit=False,
                info={"database_authorization_signing_secret": secret},
            ),
            secret_cipher=ApiKeyCipher("test"),
            audit_signing_key="test",
            audit_signing_key_id="test",
            database_authorization_signing_secret=secret,
            authorization_context=authorization,
        )

    return kernel, factory


@pytest.mark.asyncio
@pytest.mark.usefixtures("fresh_f07_database")
async def test_judge_cassette_keyed_by_judge_payload_digest(datasets, isolated_database):
    from app.application.evaluation.judge_service import KERNEL, record_judge_cassette
    from app.application.evaluation.trajectory_builder import (
        APPROVAL_EVENT_TYPES,
        FORMAL_EVENT_TYPES,
        build_cassette,
    )
    from app.domain.evaluation.cassette import (
        JudgeCassette,
        cassette_digest,
        judge_subject_digest,
    )
    from app.domain.evaluation.errors import ReplayMismatch

    ds, scope, principal, _, _ = datasets
    # A terminal Run with formal events, physical sends and response captures; the
    # Judge Run's facts have exactly this shape (purpose evaluation_judge).
    judge_run, sends = await _subject_run(
        ds, scope, principal, isolated_database, capture_final=True
    )
    intent = {"id": uuid4(), "run_id": judge_run, "materials": {"subject": _SUBJECT}}
    engine, _ = isolated_database
    kernel, uow = _kernel_uow(engine)
    try:
        async with uow(KERNEL) as work:
            published = await record_judge_cassette(work, scope, intent)
            await work.commit()
        assert published is not None
        async with uow(KERNEL) as work:
            repo = work.evaluation_recording
            events = await repo.formal_events(scope, judge_run, FORMAL_EVENT_TYPES)
            dispatches = await repo.dispatches_for_run(scope, judge_run)
            responses = await repo.responses_for_run(scope, judge_run)
            cassette = await repo.judge_cassette(
                scope, judge_run, subject_output_digest=judge_subject_digest(_SUBJECT)
            )
            # Byte-identical subject output is required; any change fails closed.
            changed = {**_SUBJECT, "content": "subject answer."}
            with pytest.raises(ReplayMismatch) as mismatch:
                await repo.judge_cassette(
                    scope, judge_run, subject_output_digest=judge_subject_digest(changed)
                )
            with pytest.raises(ReplayMismatch) as missing:
                await repo.judge_cassette(
                    scope, uuid4(), subject_output_digest=judge_subject_digest(_SUBJECT)
                )
            # A judge cassette is never served as a subject cassette.
            with pytest.raises(ValidationError):
                await repo.cassette(scope, published[0])
    finally:
        await kernel.dispose()
    assert mismatch.value.reason == "judge_input_changed"
    assert missing.value.reason == "cassette_missing"
    assert isinstance(cassette, JudgeCassette)
    # Same ordering scheme as the subject cassette: no second scheme for Judge calls.
    expected = build_cassette(
        judge_run,
        dispatches,
        responses,
        steps=[e for e in events if e["event_type"] not in APPROVAL_EVENT_TYPES],
        approvals=[e for e in events if e["event_type"] in APPROVAL_EVENT_TYPES],
    )
    assert cassette.entries == expected.entries
    # The stored digest covers the subject binding: it is not the plain cassette digest.
    assert published[1] == cassette_digest(cassette)
    assert published[1] != cassette_digest(expected)
    assert len(cassette.entries) == sends
    # Keyed by the Judge request payload digest of each physical send.
    assert [e.native_payload_digest for e in cassette.entries] == [
        next(d for d in dispatches if d["call_identity"] == call)["native_payload_digest"]
        for call in ("model:0:1", "model:0:2", "model:1:1")
    ]
    assert cassette.subject_output_digest == judge_subject_digest(_SUBJECT)
    assert cassette.complete


def _reconcile_work(intent, recording):
    from app.domain.models.scope import Principal

    principal = Principal(user_id="owner")
    batch = SimpleNamespace(
        lock=AsyncMock(),
        get=AsyncMock(return_value={"status": "running", "principal": principal.model_dump()}),
        cancellation_requested=AsyncMock(return_value=False),
        receipt=AsyncMock(return_value={"status": "accepted"}),
    )
    judges = SimpleNamespace(
        observe_unknown=AsyncMock(),
        active=AsyncMock(return_value=[intent]),
        get=AsyncMock(return_value=intent),
        projection=AsyncMock(return_value={"terminal": True, "status": "completed", "state": {}}),
        current=AsyncMock(return_value=(SimpleNamespace(), principal)),
        authorize_run=AsyncMock(),
        unsafe=AsyncMock(return_value=False),
        output=AsyncMock(return_value="{}"),
        update=AsyncMock(),
    )
    return SimpleNamespace(
        evaluation_batch=batch,
        evaluation_judge=judges,
        evaluation_review=SimpleNamespace(requirements=AsyncMock(return_value={})),
        evaluation_execution=SimpleNamespace(withdraw_unaccepted=AsyncMock()),
        evaluation_score=SimpleNamespace(
            revision=AsyncMock(return_value=0), append=AsyncMock(return_value=1)
        ),
        evaluation_recording=recording,
        commit=AsyncMock(),
    )


def _intent(run_id):
    from app.domain.execution.commands import CommandEnvelope

    envelope = CommandEnvelope(
        command_id=uuid4(),
        command_type="CreateRun",
        command_schema_version=1,
        stream_type="run",
        stream_id=str(run_id),
        owner_user_id="owner",
        team_id=None,
        correlation_id=uuid4(),
        causation_id=None,
        issued_at=datetime.now(UTC),
        payload={},
    )
    return {
        "id": uuid4(),
        "run_id": run_id,
        "status": "submitted",
        "envelope": envelope.model_dump(mode="json"),
        "cancel_envelope": None,
        "rubric_id": uuid4(),
        "materials": {
            "rubric": [{"id": "correctness", "evidence_required": False}],
            "subject": _SUBJECT,
            "evidence": {},
            "unavailable": {},
        },
        "rescore": None,
    }


@pytest.mark.asyncio
async def test_settled_judge_run_publishes_its_cassette_with_subject_digest(monkeypatch):
    import app.domain.evaluation.judge_protocol as protocol
    from app.application.evaluation.judge_service import JudgeService
    from app.domain.evaluation.cassette import JudgeCassette, judge_subject_digest
    from app.domain.evaluation.judge_output import JudgeDimension, JudgeOutput
    from app.domain.models.scope import OwnerScope

    output = JudgeOutput(
        status="complete",
        dimensions=(JudgeDimension(name="correctness", score=1, reason="ok", evidence=()),),
        unavailable_reason=None,
    )
    monkeypatch.setattr(protocol, "validate_output", lambda text, materials: output)
    from app.application.evaluation.trajectory_builder import _identity
    from app.application.execution.activity_types import MODEL_CALL

    run_id = uuid4()
    intent = _intent(run_id)
    activity = _identity(run_id, 0, "model:0", 0)
    requested = {
        "stream_version": 2,
        "event_type": "ActivityRequested",
        "payload": {"activity_id": str(activity), "activity_type": MODEL_CALL},
    }
    dispatch = {
        "call_identity": "model:0:0",
        "activity_id": activity,
        "generation": 0,
        "claim_generation": 1,
        "attempt_id": "a:1",
        "logical_group": "invoke:0",
        "ordinal": 0,
        "native_payload_digest": "a" * 64,
        "request": {"model": "judge-model"},
        "provider": "openai",
        "configured_model": "judge-model",
        "settlement": {"usage": {"total_tokens": 3}},
    }
    recording = SimpleNamespace(
        formal_events=AsyncMock(return_value=[requested]),
        dispatches_for_run=AsyncMock(return_value=[dispatch]),
        responses_for_run=AsyncMock(
            return_value=[{"call_identity": "model:0:0", "body": {"content": "{}"}}]
        ),
        publish_cassette=AsyncMock(return_value=(uuid4(), "b" * 64)),
    )
    work = _reconcile_work(intent, recording)

    @asynccontextmanager
    async def factory(_authorization):
        yield work

    service = JudgeService(factory, None, None, None, execution_policy=None)
    assert await service.reconcile_batch(OwnerScope.personal("owner"), uuid4()) == 1
    cassette, job_id = recording.publish_cassette.await_args.args[1:]
    assert isinstance(cassette, JudgeCassette)
    assert cassette.run_id == run_id
    assert job_id == intent["id"]
    assert cassette.subject_output_digest == judge_subject_digest(_SUBJECT)
    assert [(e.logical_identity, e.native_payload_digest) for e in cassette.entries] == [
        ("model:0", "a" * 64)
    ]
    assert work.evaluation_score.append.await_args.kwargs["judge_run_id"] == run_id


@pytest.mark.asyncio
async def test_failed_judge_run_publishes_no_cassette():
    from app.application.evaluation.judge_service import JudgeService
    from app.domain.models.scope import OwnerScope

    intent = _intent(uuid4())
    recording = SimpleNamespace(publish_cassette=AsyncMock())
    work = _reconcile_work(intent, recording)
    work.evaluation_judge.projection = AsyncMock(
        return_value={"terminal": True, "status": "failed", "state": {}}
    )

    @asynccontextmanager
    async def factory(_authorization):
        yield work

    service = JudgeService(factory, None, None, None, execution_policy=None)
    assert await service.reconcile_batch(OwnerScope.personal("owner"), uuid4()) == 1
    recording.publish_cassette.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fresh_f07_database")
async def test_judge_cassette_is_idempotent_and_scope_isolated(datasets, isolated_database):
    from sqlalchemy import text

    from app.application.evaluation.judge_service import KERNEL, record_judge_cassette
    from app.domain.evaluation.cassette import judge_subject_digest
    from app.domain.evaluation.errors import ReplayMismatch
    from app.domain.models.scope import OwnerScope

    ds, scope, principal, _, _ = datasets
    judge_run, _ = await _subject_run(ds, scope, principal, isolated_database, capture_final=True)
    intent = {"id": uuid4(), "run_id": judge_run, "materials": {"subject": _SUBJECT}}
    engine, _ = isolated_database
    kernel, uow = _kernel_uow(engine)
    try:
        published = []
        for _ in range(2):  # a re-reconcile of the same settled Judge Run
            async with uow(KERNEL) as work:
                published.append(await record_judge_cassette(work, scope, intent))
                await work.commit()
        async with uow(KERNEL) as work:
            rows = await work.db_session.scalar(
                text("SELECT count(*) FROM evaluation_model_cassettes WHERE run_id=:run"),
                {"run": judge_run},
            )
            with pytest.raises(ReplayMismatch) as other:
                await work.evaluation_recording.judge_cassette(
                    OwnerScope.personal("someone-else"),
                    judge_run,
                    subject_output_digest=judge_subject_digest(_SUBJECT),
                )
    finally:
        await kernel.dispose()
    assert published[0] == published[1]
    assert rows == 1
    assert other.value.reason == "cassette_missing"


@pytest.mark.asyncio
@pytest.mark.usefixtures("fresh_f07_database")
async def test_publish_db_error_stays_in_savepoint_and_transaction_commits(
    datasets, isolated_database, caplog
):
    from sqlalchemy import text

    from app.application.evaluation.judge_service import (
        KERNEL,
        guarded_judge_cassette,
        record_judge_cassette,
    )

    ds, scope, principal, _, _ = datasets
    judge_run, _ = await _subject_run(ds, scope, principal, isolated_database, capture_final=True)
    intent = {"id": uuid4(), "run_id": judge_run, "materials": {"subject": _SUBJECT}}
    engine, _ = isolated_database
    kernel, uow = _kernel_uow(engine)
    try:
        async with uow(KERNEL) as work:

            async def broken(*_args):
                await work.db_session.execute(text("SELECT 1/0"))  # a real DB error

            real = work.evaluation_recording.publish_cassette
            work.evaluation_recording.publish_cassette = broken
            await guarded_judge_cassette(work, scope, intent)
            # The outer transaction is still usable and commits later writes (the score).
            work.evaluation_recording.publish_cassette = real
            published = await record_judge_cassette(work, scope, intent)
            await work.commit()
        async with uow(KERNEL) as work:
            stored = await work.db_session.scalar(
                text("SELECT count(*) FROM evaluation_model_cassettes WHERE id=:id"),
                {"id": published[0]},
            )
    finally:
        await kernel.dispose()
    assert stored == 1
    assert "judge_cassette_publish_failed" in caplog.text
    assert "division by zero" not in caplog.text


@pytest.mark.asyncio
async def test_reconcile_commits_score_when_cassette_publish_raises_db_error(monkeypatch):
    from sqlalchemy.exc import DBAPIError

    import app.domain.evaluation.judge_protocol as protocol
    from app.application.evaluation.judge_service import JudgeService
    from app.domain.evaluation.judge_output import JudgeDimension, JudgeOutput
    from app.domain.models.scope import OwnerScope

    output = JudgeOutput(
        status="complete",
        dimensions=(JudgeDimension(name="correctness", score=1, reason="ok", evidence=()),),
        unavailable_reason=None,
    )
    monkeypatch.setattr(protocol, "validate_output", lambda text, materials: output)
    intent = _intent(uuid4())
    recording = SimpleNamespace(
        dispatches_for_run=AsyncMock(side_effect=DBAPIError("stmt", {}, Exception("boom"))),
    )
    work = _reconcile_work(intent, recording)
    savepoints = []

    @asynccontextmanager
    async def begin_nested():
        savepoints.append("entered")
        yield

    work.db_session = SimpleNamespace(begin_nested=begin_nested)

    @asynccontextmanager
    async def factory(_authorization):
        yield work

    service = JudgeService(factory, None, None, None, execution_policy=None)
    assert await service.reconcile_batch(OwnerScope.personal("owner"), uuid4()) == 1
    assert savepoints == ["entered"]
    work.evaluation_score.append.assert_awaited_once()
    assert work.evaluation_judge.update.await_args.kwargs["status"] == "settled"
    work.commit.assert_awaited()
