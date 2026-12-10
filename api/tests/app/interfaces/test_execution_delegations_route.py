"""P3-07: ``GET /api/execution-runs/{run_id}/delegations``: child Runs, status, no tokens."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.ports.execution_view import ViewNotFound
from app.application.services.execution_view_service import ExecutionViewService
from app.domain.models.scope import OwnerScope, Principal, WorkspaceContext
from app.interfaces.auth_dependencies import get_current_principal, get_workspace_context
from app.interfaces.endpoints.routes import create_api_routes
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.service_dependencies import get_execution_view_service

SCOPE = OwnerScope.personal("u")
NOW = datetime(2026, 12, 3, tzinfo=UTC)


class DelegationsPort:
    def __init__(self):
        self.visible, self.stored, self.calls = set(), {}, []

    @asynccontextmanager
    async def transaction(self, **kwargs):
        yield "session"

    async def capture_run(self, session, scope, run_id):
        self.calls.append(("capture_run", scope, run_id))
        if run_id not in self.visible:
            raise ViewNotFound("run does not exist")

    async def delegations(self, session, scope, run_id):
        self.calls.append(("delegations", scope, run_id))
        return self.stored[run_id]


@pytest.fixture
def client():
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(create_api_routes(), prefix="/api")
    port = DelegationsPort()
    service = ExecutionViewService(port, cursor_secret=b"0123456789abcdef")
    principal = Principal(user_id="u")
    app.dependency_overrides[get_current_principal] = lambda: principal
    app.dependency_overrides[get_workspace_context] = lambda: WorkspaceContext(
        principal=principal, scope=SCOPE
    )
    app.dependency_overrides[get_execution_view_service] = lambda: service
    with TestClient(app) as http:
        yield http, port


def _row(run, **extra):
    return {
        "delegation_id": uuid4(),
        "root_run_id": run,
        "parent_run_id": run,
        "child_run_id": uuid4(),
        "invocation_id": uuid4(),
        "brief": "Find fact 3.",
        "budget_fraction": 0.25,
        "status": "completed",
        "child_status": "completed",
        "started_at": NOW,
        "finished_at": NOW,
        "failure_code": None,
        **extra,
    }


def test_p3_run_delegations_route_lists_children_with_status(client):
    http, port = client
    run = uuid4()
    port.visible.add(run)
    first = _row(run)
    second = _row(run, status="unknown", child_status="cancelled", finished_at=None)
    port.stored[run] = [first, second]

    response = http.get(f"/api/execution-runs/{run}/delegations")

    assert response.status_code == 200
    items = response.json()["data"]["items"]
    assert [item["child_run_id"] for item in items] == [
        str(first["child_run_id"]),
        str(second["child_run_id"]),
    ]
    assert [(item["status"], item["child_status"]) for item in items] == [
        ("completed", "completed"),
        ("unknown", "cancelled"),
    ]
    assert items[0]["brief"] == "Find fact 3."
    # Visibility first, then the read; never a token count in the contract.
    assert [call[0] for call in port.calls] == ["capture_run", "delegations"]
    assert not any("token" in key or "usage" in key for key in items[0])


def test_p3_run_delegations_route_hides_invisible_runs(client):
    http, port = client
    response = http.get(f"/api/execution-runs/{uuid4()}/delegations")
    assert response.status_code == 404
    assert [call[0] for call in port.calls] == ["capture_run"]
