# ruff: noqa: F401,F811
"""Rerecord (P5-A11, plan A): a one-slot retry_failed sub-batch re-runs the source case."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text

from tests.app.alembic.test_execution_view_migration import isolated_database
from tests.app.application.services.test_execution_usage_postgres import fresh_f07_database
from tests.app.infrastructure.repositories.test_evaluation_batch_repository import (
    actual_handler,
    scheduled_batch,
)
from tests.app.infrastructure.repositories.test_evaluation_budget_binding import (
    budget_binding_fixture,
)
from tests.app.infrastructure.repositories.test_evaluation_configuration_repository import (
    configurations,
)
from tests.app.infrastructure.repositories.test_evaluation_dataset_repository import datasets

KERNEL_AUTH = "execution-kernel"
SELECTIONS = [{"tool": "read_file", "allowed_fields": ["success"]}]


class Views:
    """Run visibility: Runs admitted by a batch only once the batch has admitted them."""

    def __init__(self):
        self.absent = set()

    async def get_view(self, scope, run_id, at=None):
        from app.application.ports.execution_view import ViewNotFound

        if run_id in self.absent:
            raise ViewNotFound("run does not exist")
        return object()


async def _finished_parent(fixture):
    """A recorded-suite batch whose first slot's Run was admitted and reached a terminal state."""
    from app.domain.execution.commands import CommandEnvelope
    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.execution.postgres_formal_projector import PostgresFormalProjector

    _, scope, _, _, _, _, factory = fixture
    service, scheduler, parent = await scheduled_batch(fixture)
    await scheduler.tick(datetime.now(UTC))
    async with factory(AuthorizationContext.system(KERNEL_AUTH)) as work:
        row = (await work.evaluation_batch.results(scope, parent.id))[0]
    handler = actual_handler(fixture, scheduler.execution_policy)
    create = CommandEnvelope.model_validate(row["envelope"])
    assert (await handler.handle(create)).status == "accepted"
    for kind, payload in (
        ("StartRun", {}),
        ("FailRun", {"failure_code": "ACTIVITY_HANDLER_ERROR", "retryable": False}),
    ):
        command = create.model_copy(
            update={
                "command_id": uuid4(),
                "command_type": kind,
                "command_schema_version": 1,
                "expected_stream_version": None,
                "payload": payload,
            }
        )
        assert (await handler.handle(command)).status == "accepted"
    await PostgresFormalProjector(
        session_factory=handler._session_factory,
        authorization=AuthorizationContext.system(KERNEL_AUTH),
    ).run_once(scope, limit=100)
    await scheduler.tick(datetime.now(UTC))
    return service, scheduler, parent, row


async def _recording(service, scope, principal, run_id, *, finish=True):
    """A recording job of ``run_id``; ``finish`` moves it to a terminal state (failed)."""
    job = await service.create(scope, principal, run_id, SELECTIONS, request_id=str(uuid4()))
    if finish:
        async with service.uow_factory(service.auth(scope, principal)) as uow:
            token = await uow.evaluation_recording.claim(scope, job.id)
            await uow.evaluation_recording.fail(scope, job.id, token, "cassette_payload_mismatch")
            await uow.commit()
    return job


async def _job(service, scope, principal, job_id):
    async with service.uow_factory(service.auth(scope, principal)) as uow:
        return await uow.evaluation_recording.job(scope, job_id)


async def _expire_lease(job_id):
    from tests.app.execution_test_support import execution_admin_session

    async with execution_admin_session() as db:
        await db.execute(
            text("UPDATE evaluation_recording_jobs SET lease_until=NULL WHERE id=:id"),
            {"id": job_id},
        )
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fresh_f07_database")
async def test_rerecord_submits_one_slot_sub_batch_bound_to_its_predicted_run(
    budget_binding_fixture,
):  # P5-A11
    from app.application.evaluation.recording_service import RecordingService
    from app.application.evaluation.recording_worker import RecordingWorker
    from app.domain.models.authorization import AuthorizationContext
    from tests.app.execution_test_support import execution_admin_session

    fixture = budget_binding_fixture
    suites, scope, principal, _, _, _, factory = fixture
    _, scheduler, parent, source = await _finished_parent(fixture)
    views = Views()
    service = RecordingService(suites.uow_factory, source=SimpleNamespace(views=views))
    original = await _recording(service, scope, principal, source["run_id"])

    job = await service.rerecord(scope, principal, original.id, request_id="rerecord-1")
    views.absent.add(job.source_run_id)
    assert job.status == "queued"
    assert job.result_version is None
    assert job.id != original.id
    assert job.source_run_id != source["run_id"]
    # Same request -> same job; the original is untouched.
    assert await service.rerecord(scope, principal, original.id, request_id="rerecord-1") == job
    assert (await _job(service, scope, principal, original.id))["status"] == "failed"
    saved = await _job(service, scope, principal, job.id)
    assert saved["selection"] == (await _job(service, scope, principal, original.id))["selection"]
    # The pending source Run does not exist yet, yet status/list stay readable.
    assert (await service.status(scope, principal, job.id)).status == "queued"
    listed = await service.list_jobs(scope, principal)
    assert {item.id for item in listed.items} >= {original.id, job.id}

    async with factory(AuthorizationContext.system(KERNEL_AUTH)) as work:
        child = await work.evaluation_batch.rerecord_source(scope, job.id)
        assert child["run_id"] is None
        assert child["batch_status"] == "created"
        batch = await work.evaluation_batch.get(scope, child["batch_id"])
        assert batch["parent_batch"] == parent.id
        assert batch["selected_slots"] == [str(source["id"])]
        assert batch["suite_version"] == source_suite(fixture)
    async with execution_admin_session() as db:
        audits = (
            await db.execute(
                text(
                    "SELECT action,resource_id FROM audit_logs WHERE request_id='rerecord-1' ORDER BY action"
                )
            )
        ).all()
    assert [tuple(a) for a in audits] == [
        ("evaluation.batch.retry_failed", str(child["batch_id"])),
        ("evaluation.recording.rerecord", str(job.id)),
    ]

    # Before the sub-batch admits its Run, the worker defers instead of failing.
    worker = RecordingWorker(service, object_lifecycle=None, trajectories=True)
    await worker.generate(scope, principal, job.id)
    pending = await _job(service, scope, principal, job.id)
    assert pending["status"] == "queued"
    assert pending["error"] is None
    assert pending["lease_until"] is not None
    assert pending["lease_until"] > datetime.now(UTC)
    await worker.generate(scope, principal, job.id)  # still leased: not claimed again
    assert (await _job(service, scope, principal, job.id))["status"] == "queued"

    # The scheduler materializes exactly the source slot, admitted as the predicted Run.
    for _ in range(4):
        await scheduler.tick(datetime.now(UTC))
    async with factory(AuthorizationContext.system(KERNEL_AUTH)) as work:
        [row] = await work.evaluation_batch.results(scope, child["batch_id"])
        assert row["run_id"] == job.source_run_id
        assert row["attempt"] == 0
        assert (row["case_revision_id"], row["config_version_id"], row["repetition"]) == (
            source["case_revision_id"],
            source["config_version_id"],
            source["repetition"],
        )
        assert (await work.evaluation_batch.rerecord_source(scope, job.id))["run_id"] == row[
            "run_id"
        ]
    await _expire_lease(job.id)
    await worker.generate(scope, principal, job.id)
    assert (await _job(service, scope, principal, job.id))["status"] == "queued"


def source_suite(fixture):
    return fixture[3].id


@pytest.mark.asyncio
@pytest.mark.usefixtures("fresh_f07_database")
async def test_rerecord_job_fails_closed_when_its_sub_batch_ends_without_the_run(
    budget_binding_fixture,
):
    from app.application.evaluation.recording_service import RecordingService
    from app.application.evaluation.recording_worker import RecordingWorker
    from app.domain.models.authorization import AuthorizationContext
    from tests.app.execution_test_support import execution_admin_session

    fixture = budget_binding_fixture
    suites, scope, principal, _, _, _, factory = fixture
    _, _, _, source = await _finished_parent(fixture)
    views = Views()
    service = RecordingService(suites.uow_factory, source=SimpleNamespace(views=views))
    original = await _recording(service, scope, principal, source["run_id"])
    job = await service.rerecord(scope, principal, original.id, request_id="rerecord-2")
    async with factory(AuthorizationContext.system(KERNEL_AUTH)) as work:
        child = await work.evaluation_batch.rerecord_source(scope, job.id)
    async with execution_admin_session() as db:
        await db.execute(
            text("UPDATE evaluation_batches SET status='rejected' WHERE id=:id"),
            {"id": child["batch_id"]},
        )
        await db.commit()
    await RecordingWorker(service, object_lifecycle=None).generate(scope, principal, job.id)
    failed = await _job(service, scope, principal, job.id)
    assert (failed["status"], failed["error"]) == ("failed", "rerecord_source_unavailable")


@pytest.mark.asyncio
@pytest.mark.usefixtures("fresh_f07_database")
async def test_rerecord_refuses_busy_jobs_and_sources_outside_a_batch(budget_binding_fixture):
    from app.application.evaluation.recording_service import RecordingService
    from app.domain.evaluation.errors import DatasetConflict, DatasetNotFound

    suites, scope, principal, _, _, _, _ = budget_binding_fixture
    views = Views()
    service = RecordingService(suites.uow_factory, source=SimpleNamespace(views=views))
    loose = uuid4()
    queued = await _recording(service, scope, principal, loose, finish=False)
    with pytest.raises(DatasetConflict, match="recording_busy"):
        await service.rerecord(scope, principal, queued.id, request_id=str(uuid4()))
    finished = await _recording(service, scope, principal, loose)
    with pytest.raises(DatasetConflict, match="rerecord_source_not_batch"):
        await service.rerecord(scope, principal, finished.id, request_id=str(uuid4()))
    with pytest.raises(DatasetNotFound):
        await service.rerecord(scope, principal, uuid4(), request_id=str(uuid4()))
    with pytest.raises(ValueError, match="request_id_required"):
        await service.rerecord(scope, principal, finished.id, request_id=" ")


@pytest.mark.parametrize(
    ("source", "decision"),
    [
        (None, "ready"),
        ({"run_id": None, "execution_status": None, "batch_status": "created"}, "wait"),
        (
            {"run_id": None, "execution_status": None, "batch_status": "rejected"},
            "rerecord_source_unavailable",
        ),
        ({"run_id": "R", "execution_status": "queued", "batch_status": "running"}, "wait"),
        ({"run_id": "R", "execution_status": "succeeded", "batch_status": "running"}, "ready"),
        (
            {"run_id": "R", "execution_status": "failed", "batch_status": "completed_with_errors"},
            "rerecord_source_failed",
        ),
        (
            {"run_id": "R", "execution_status": "queued", "batch_status": "cancelled"},
            "rerecord_source_unavailable",
        ),
        # A scheduler retry admitted another Run: this job cannot follow it.
        (
            {"run_id": "OTHER", "execution_status": "succeeded", "batch_status": "completed"},
            "rerecord_source_unavailable",
        ),
    ],
)
def test_rerecord_readiness(source, decision):
    from app.application.evaluation.recording_worker import rerecord_readiness

    assert rerecord_readiness(source, "R") == decision


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["replay_full", "isolated"])
async def test_rerecord_requires_a_recorded_suite(monkeypatch, mode):
    from contextlib import asynccontextmanager

    from app.application.evaluation.recording_service import RecordingService
    from app.domain.evaluation import configuration
    from app.domain.evaluation.errors import DatasetConflict
    from app.domain.models.scope import OwnerScope, Principal

    calls = []

    class Receipts:
        async def authorize(self, *args, **kwargs):
            pass

        async def lock_request(self, *args):
            pass

        async def receipt(self, *args):
            return None

    class Recordings:
        async def job(self, scope, job_id):
            return {"id": job_id, "status": "ready", "source_run_id": uuid4(), "selection": []}

        async def create(self, *args):
            calls.append("create")

    class Batches:
        new_command = None

        async def attempt_for_run(self, scope, run_id):
            return {"batch_id": uuid4(), "result_id": uuid4()}

        async def get(self, scope, batch_id):
            return {"id": batch_id, "suite_version": uuid4()}

        async def submit(self, *args):
            calls.append("submit")

    class Configurations:
        async def get_version(self, scope, kind, identity):
            return {"mode": mode}

    @asynccontextmanager
    async def uow_factory(auth):
        yield SimpleNamespace(
            evaluation_dataset=Receipts(),
            evaluation_recording=Recordings(),
            evaluation_batch=Batches(),
            evaluation_configuration=Configurations(),
        )

    monkeypatch.setattr(
        configuration.SuiteVersion,
        "model_validate",
        classmethod(lambda cls, value: SimpleNamespace(mode=value["mode"])),
    )
    service = RecordingService(uow_factory, source=None)
    with pytest.raises(DatasetConflict, match="rerecord_requires_recorded_suite"):
        await service.rerecord(
            OwnerScope.personal("u1"), Principal(user_id="u1"), uuid4(), request_id="r"
        )
    assert calls == []
