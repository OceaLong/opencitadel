"""P3-10: ``/api/execution-runs/{run_id}/input-requests`` list and answer routes."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.ports.mcp_ports import McpInputAnswer
from app.domain.errors import ForbiddenError
from app.domain.models.scope import OwnerScope, Principal, WorkspaceContext
from app.domain.models.user import GlobalRole
from app.interfaces.auth_dependencies import (
    get_current_principal,
    get_workspace_context,
    require_non_auditor,
)
from app.interfaces.endpoints.routes import create_api_routes
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.service_dependencies import get_input_request_store

NOW = datetime(2026, 12, 4, tzinfo=UTC)


def _item(run_id, request_id, status="pending"):
    return {
        "request_id": request_id,
        "run_id": run_id,
        "invocation_id": uuid4(),
        "activity_id": uuid4(),
        "server": "fixture",
        "kind": "elicitation",
        "status": status,
        "message": "收件人？",
        "requested_schema": {"type": "object", "properties": {"name": {"type": "string"}}},
        "choices": [],
        "created_at": NOW,
        "expires_at": NOW,
        "answered_at": None,
    }


class Store:
    def __init__(self):
        self.calls = []

    async def list_for_run(self, scope, run_id, *, status=None):
        self.calls.append(("list", scope, run_id, status))
        return [_item(run_id, uuid4())]

    async def answer(self, scope, principal, run_id, request_id, answer):
        self.calls.append(("answer", scope, principal.user_id, run_id, request_id, answer))
        if principal.user_id == "intruder":
            raise ForbiddenError("no")
        return _item(run_id, request_id, status="answered")


def _client(principal, scope):
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(create_api_routes(), prefix="/api")
    store = Store()
    app.dependency_overrides[get_current_principal] = lambda: principal

    def non_auditor():
        if principal.is_auditor:
            raise ForbiddenError("auditor")
        return principal

    app.dependency_overrides[require_non_auditor] = non_auditor
    app.dependency_overrides[get_workspace_context] = lambda: WorkspaceContext(
        principal=principal, scope=scope
    )
    app.dependency_overrides[get_input_request_store] = lambda: store
    return TestClient(app), store


@pytest.fixture
def owner():
    principal = Principal(user_id="u")
    return _client(principal, OwnerScope.personal("u"))


def test_p3_list_pending_input_requests_in_caller_scope(owner):
    http, store = owner
    run = uuid4()
    response = http.get(f"/api/execution-runs/{run}/input-requests?status=pending")
    assert response.status_code == 200
    (item,) = response.json()["data"]["items"]
    assert item["message"] == "收件人？"
    assert item["status"] == "pending"
    assert store.calls == [("list", OwnerScope.personal("u"), run, "pending")]


def test_p3_answer_forwards_action_and_content(owner):
    http, store = owner
    run, request_id = uuid4(), uuid4()
    response = http.post(
        f"/api/execution-runs/{run}/input-requests/{request_id}/commands/answer",
        json={"action": "accept", "content": {"name": "张三"}},
    )
    assert response.status_code == 200
    assert response.json()["data"]["status"] == "answered"
    assert store.calls[-1] == (
        "answer",
        OwnerScope.personal("u"),
        "u",
        run,
        request_id,
        McpInputAnswer(action="accept", content={"name": "张三"}),
    )


def test_p3_answer_rejects_unknown_actions_and_fields(owner):
    http, store = owner
    url = f"/api/execution-runs/{uuid4()}/input-requests/{uuid4()}/commands/answer"
    assert http.post(url, json={"action": "approve"}).status_code in (400, 422)
    assert http.post(url, json={"action": "decline", "extra": 1}).status_code in (400, 422)
    assert store.calls == []


def test_p3_auditor_cannot_answer():
    auditor = Principal(user_id="a", global_role=GlobalRole.AUDITOR)
    http, store = _client(auditor, OwnerScope.personal("a"))
    response = http.post(
        f"/api/execution-runs/{uuid4()}/input-requests/{uuid4()}/commands/answer",
        json={"action": "decline"},
    )
    assert response.status_code == 403
    assert store.calls == []


def test_p3_store_refusal_is_forbidden():
    http, _ = _client(Principal(user_id="intruder"), OwnerScope.personal("intruder"))
    response = http.post(
        f"/api/execution-runs/{uuid4()}/input-requests/{uuid4()}/commands/answer",
        json={"action": "decline"},
    )
    assert response.status_code == 403
