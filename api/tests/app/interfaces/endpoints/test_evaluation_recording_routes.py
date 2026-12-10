# ruff: noqa: F811
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from tests.app.alembic.test_execution_view_migration import isolated_database  # noqa: F401
from tests.app.application.services.test_execution_usage_postgres import (
    fresh_f07_database,  # noqa: F401
)
from tests.app.infrastructure.repositories.test_evaluation_dataset_repository import (
    datasets,  # noqa: F401
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]


async def test_async_recording_http_create_status_and_no_early_result(datasets):
    from app.application.evaluation.recording_service import RecordingService
    from app.domain.models.scope import WorkspaceContext
    from app.interfaces.auth_dependencies import get_workspace_context
    from app.interfaces.endpoints.evaluation_recording_routes import router
    from app.interfaces.errors.exception_handlers import register_exception_handlers
    from app.interfaces.service_dependencies import get_recording_service

    ds, scope, principal, _, _ = datasets

    class Views:
        async def get_view(self, *args):
            return object()

    service = RecordingService(ds.uow_factory, source=SimpleNamespace(views=Views()))
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router)
    app.dependency_overrides[get_workspace_context] = lambda: WorkspaceContext(
        scope=scope, principal=principal
    )
    app.dependency_overrides[get_recording_service] = lambda: service
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/evaluation/recordings",
            json={
                "run_id": str(uuid4()),
                "request_id": str(uuid4()),
                "selections": [{"tool": "read", "allowed_fields": ["success"]}],
            },
        )
        assert result.status_code == 202, result.text
        assert result.json()["code"] == 202
        value = result.json()["data"]
        assert value["status"] == "queued"
        assert value["result_version"] is None
        status = await client.get("/evaluation/recordings/" + value["id"])
        assert status.status_code == 200
        assert status.headers["cache-control"] == "no-store"
        result = await client.get("/evaluation/recordings/" + value["id"] + "/result")
        assert result.status_code == 409
        for field in ["storage_key", "principal", "selection", "connector_bindings"]:
            assert field not in status.text


async def test_rerecord_http_202_queued_job_and_refusals_map_to_409():
    from app.domain.evaluation.errors import DatasetConflict
    from app.domain.evaluation.recording import RecordingJob
    from app.domain.models.scope import OwnerScope, Principal, WorkspaceContext
    from app.interfaces.auth_dependencies import get_workspace_context
    from app.interfaces.endpoints.evaluation_recording_routes import router
    from app.interfaces.errors.exception_handlers import register_exception_handlers
    from app.interfaces.service_dependencies import get_recording_service

    calls = []
    queued = RecordingJob(id=uuid4(), source_run_id=uuid4())

    class Service:
        async def rerecord(self, scope, principal, job_id, *, request_id):
            calls.append((job_id, request_id))
            if request_id == "not-batch":
                raise DatasetConflict("rerecord_source_not_batch")
            return queued

    principal = Principal(user_id="u1")
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router)
    app.dependency_overrides[get_workspace_context] = lambda: WorkspaceContext(
        scope=OwnerScope.personal("u1"), principal=principal
    )
    app.dependency_overrides[get_recording_service] = lambda: Service()
    original = uuid4()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        url = f"/evaluation/recordings/{original}/rerecord"
        result = await client.post(url, json={"request_id": "r1"})
        assert result.status_code == 202, result.text
        assert result.json()["data"]["id"] == str(queued.id)
        assert result.json()["data"]["status"] == "queued"
        assert (await client.post(url, json={"request_id": "not-batch"})).status_code == 409
        assert (await client.post(url, json={"request_id": "r", "x": 1})).status_code in {400, 422}
    assert calls == [(original, "r1"), (original, "not-batch")]
