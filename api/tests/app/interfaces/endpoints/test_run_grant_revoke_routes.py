"""POST /execution-runs/{run_id}/grant/revoke: user revocation of a Run's grant."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.domain.errors import ConflictError, ForbiddenError
from app.domain.models.scope import OwnerScope, Principal, WorkspaceContext
from app.domain.models.user import GlobalRole
from app.interfaces.auth_dependencies import get_current_principal, get_workspace_context
from app.interfaces.endpoints.execution_view_routes import router
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.service_dependencies import get_agent_service


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router, prefix="/api")
    register_exception_handlers(app)
    principal = Principal(user_id="owner")
    scope = OwnerScope.team("owner", "team-1")
    app.dependency_overrides[get_current_principal] = lambda: principal
    app.dependency_overrides[get_workspace_context] = lambda: WorkspaceContext(
        principal=principal, scope=scope
    )
    service = AsyncMock()
    service.revoke_grant.return_value = True
    app.dependency_overrides[get_agent_service] = lambda: service
    run_id = uuid4()
    with TestClient(app) as http:
        yield http, service, principal, scope, run_id, f"/api/execution-runs/{run_id}/grant/revoke"


def test_revoke_passes_the_caller_for_the_owner_or_team_admin_check(client):
    http, service, principal, scope, run_id, path = client
    response = http.post(path)
    assert response.status_code == 200
    assert response.json()["data"] == {"revoked": True}
    service.revoke_grant.assert_awaited_once_with(
        run_id, owner_scope=scope, reason="requested_by_user", principal=principal
    )


def test_no_live_grant_is_not_an_error(client):
    http, service, *_, path = client
    service.revoke_grant.return_value = False
    assert http.post(path).json()["data"] == {"revoked": False}


def test_auditor_cannot_revoke(client):
    http, service, principal, *_, path = client
    principal.global_role = GlobalRole.AUDITOR
    assert http.post(path).status_code == 403
    service.revoke_grant.assert_not_called()


@pytest.mark.parametrize(
    ("error", "status"), [(ForbiddenError("private"), 403), (ConflictError("private"), 409)]
)
def test_refusals_map_to_status_without_detail(client, error, status):
    http, service, *_, path = client
    service.revoke_grant.side_effect = error
    response = http.post(path)
    assert response.status_code == status
    assert "private" not in response.text
