"""The only production recording worker records trajectories and cassettes."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest


@pytest.mark.asyncio
async def test_maintenance_constructs_worker_with_trajectories_on(monkeypatch):
    from app.infrastructure.repositories import recording_maintenance

    job_id = uuid4()
    job = {
        "id": job_id,
        "owner_user_id": "owner",
        "team_id": None,
        "principal": {"user_id": "owner"},
        "status": "queued",
        "revision": 1,
        "claim_token": None,
        "lease_until": None,
    }

    class Result:
        def mappings(self):
            return SimpleNamespace(all=lambda: [job])

    class Session:
        async def execute(self, *_args, **_kwargs):
            return Result()

    @asynccontextmanager
    async def kernel_uow(*_args):
        yield SimpleNamespace(db_session=Session())

    class Dataset:
        async def authorize(self, *_args, **_kwargs):
            return None

    @asynccontextmanager
    async def current_uow(_auth):
        yield SimpleNamespace(evaluation_dataset=Dataset())

    built = []

    class Worker:
        def __init__(self, service, lifecycle, **kwargs):
            built.append(kwargs)

        async def generate(self, scope, principal, generated_job):
            assert generated_job == job_id

    monkeypatch.setattr(recording_maintenance, "RecordingWorker", Worker)
    maintenance = recording_maintenance.RecordingMaintenance(
        kernel_uow, lambda _auth: SimpleNamespace(uow_factory=current_uow), object()
    )
    assert await maintenance.process_pending() == 1
    assert built == [{"trajectories": True}]
