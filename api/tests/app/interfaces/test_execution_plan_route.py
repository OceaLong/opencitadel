"""P3-08: ``GET /api/execution-runs/{run_id}/plan``: recorded head and version timeline."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.ports.execution_view import ViewNotFound
from app.application.services.execution_view_service import ExecutionViewService
from app.domain.execution.run_plan import new_plan, update_item
from app.domain.models.scope import OwnerScope, Principal, WorkspaceContext
from app.interfaces.auth_dependencies import get_current_principal, get_workspace_context
from app.interfaces.endpoints.routes import create_api_routes
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.service_dependencies import get_execution_view_service

SCOPE = OwnerScope.personal("u")
NOW = datetime(2026, 12, 3, tzinfo=UTC)
SECRET = "sk-ant-api03-" + "A" * 40


class PlanPort:
    def __init__(self):
        self.visible, self.stored, self.calls = set(), {}, []

    @asynccontextmanager
    async def transaction(self, **kwargs):
        yield "session"

    async def capture_run(self, session, scope, run_id):
        self.calls.append(("capture_run", scope, run_id))
        if run_id not in self.visible:
            raise ViewNotFound("run does not exist")

    async def run_plan(self, session, scope, run_id):
        self.calls.append(("run_plan", scope, run_id))
        return self.stored[run_id]


@pytest.fixture
def client():
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(create_api_routes(), prefix="/api")
    port = PlanPort()
    service = ExecutionViewService(port, cursor_secret=b"0123456789abcdef")
    principal = Principal(user_id="u")
    app.dependency_overrides[get_current_principal] = lambda: principal
    app.dependency_overrides[get_workspace_context] = lambda: WorkspaceContext(
        principal=principal, scope=SCOPE
    )
    app.dependency_overrides[get_execution_view_service] = lambda: service
    with TestClient(app) as http:
        yield http, port


def _version(plan, minutes):
    return {
        "digest": plan.digest,
        "version": plan.version,
        "created_from_round": plan.created_from_round,
        "recorded_at": NOW + timedelta(minutes=minutes),
        "body": plan.model_dump(mode="json"),
    }


def test_p3_run_plan_route_returns_head_items_and_version_timeline(client):
    http, port = client
    run = uuid4()
    port.visible.add(run)
    first = new_plan(
        run,
        [
            {"item_id": "a", "title": "Collect facts"},
            {"item_id": "b", "title": "Draft report", "depends_on": ["a"]},
        ],
        round_index=0,
        previous=None,
    )
    second = update_item(first, "a", "done", note=f"used key {SECRET}", round_index=1)
    third = new_plan(
        run,
        [*second.items, {"item_id": "c", "title": "Review"}],
        round_index=2,
        previous=second,
    )
    port.stored[run] = {
        "head": third.head().model_dump(mode="json"),
        "versions": [_version(first, 0), _version(second, 1), _version(third, 2)],
        "truncated": 0,
    }

    response = http.get(f"/api/execution-runs/{run}/plan")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["plan_id"] == str(third.plan_id)
    assert data["version"] == 3
    assert [(item["item_id"], item["status"]) for item in data["items"]] == [
        ("a", "done"),
        ("b", "pending"),
        ("c", "pending"),
    ]
    assert data["items"][1]["depends_on"] == ["a"]
    # Model-authored text is shown sanitized: no credential reaches the UI.
    assert SECRET not in response.text
    assert [
        (entry["version"], entry["round_index"], entry["kind"]) for entry in data["history"]
    ] == [(1, 0, "write"), (2, 1, "update"), (3, 2, "write")]
    assert data["history"][0]["digest"] == first.digest
    assert data["history"][1]["recorded_at"].startswith("2026-12-03T00:01")
    assert [(c["item_id"], c["status"]) for c in data["history"][1]["changes"]] == [("a", "done")]
    assert [(c["item_id"], c["status"]) for c in data["history"][2]["changes"]] == [
        ("c", "pending")
    ]
    assert [call[0] for call in port.calls] == ["capture_run", "run_plan"]


def test_p3_run_plan_route_without_a_plan_is_empty(client):
    http, port = client
    run = uuid4()
    port.visible.add(run)
    port.stored[run] = {"head": None, "versions": [], "truncated": 0}
    data = http.get(f"/api/execution-runs/{run}/plan").json()["data"]
    assert data == {"plan_id": None, "version": 0, "items": [], "history": [], "truncated": 0}


def test_p3_run_plan_route_hides_invisible_runs(client):
    http, port = client
    response = http.get(f"/api/execution-runs/{uuid4()}/plan")
    assert response.status_code == 404
    assert [call[0] for call in port.calls] == ["capture_run"]
