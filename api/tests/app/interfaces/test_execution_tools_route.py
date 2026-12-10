"""P3-06: ``GET /api/execution-runs/{run_id}/tools`` returns the Run's exposure sets, redacted."""

from contextlib import asynccontextmanager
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


class ToolsPort:
    def __init__(self):
        self.visible = set()
        self.stored = {}
        self.calls = []

    @asynccontextmanager
    async def transaction(self, **kwargs):
        yield "session"

    async def capture_run(self, session, scope, run_id):
        self.calls.append(("capture_run", scope, run_id))
        if run_id not in self.visible:
            raise ViewNotFound("run does not exist")

    async def tool_exposure(self, session, scope, run_id):
        self.calls.append(("tool_exposure", scope, run_id))
        return self.stored[run_id]


@pytest.fixture
def client():
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(create_api_routes(), prefix="/api")
    port = ToolsPort()
    service = ExecutionViewService(port, cursor_secret=b"0123456789abcdef")
    principal = Principal(user_id="u")
    app.dependency_overrides[get_current_principal] = lambda: principal
    app.dependency_overrides[get_workspace_context] = lambda: WorkspaceContext(
        principal=principal, scope=SCOPE
    )
    app.dependency_overrides[get_execution_view_service] = lambda: service
    with TestClient(app) as http:
        yield http, port


def test_p3_run_tools_route_returns_sets_redacted(client):
    http, port = client
    run = uuid4()
    port.visible.add(run)
    port.stored[run] = {
        "rows": [
            ("ask_user", "core", 0),
            ("tool_search", "core", 0),
            ("mcp_mail_send", "search", 1),
            ("mcp_crm_lookup", "search", 2),
        ],
        "plan": {
            "round": 2,
            "reason": "threshold",
            "core": ["ask_user", "tool_search"],
            "deferred_hit": ["mcp_mail_send"],
            "deferred_catalog": [
                # Hit after this plan was published: no longer in the catalog.
                {"name": "mcp_crm_lookup", "description": "Look up a customer"},
                {
                    "name": "mcp_vault_read",
                    "description": 'Read a vault entry {"api_key": "sk-live-abcdef0123456789"}',
                },
                {
                    "name": "mcp_store_get",
                    "description": "Fetch execution/results/run-1/private.json for the caller",
                },
            ],
        },
    }
    response = http.get(f"/api/execution-runs/{run}/tools")
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    data = response.json()["data"]
    assert data["reason"] == "threshold"
    assert data["core"] == ["ask_user", "tool_search"]
    # Hits come from the projection in exposure order (round, then name).
    assert data["deferred_hit"] == ["mcp_mail_send", "mcp_crm_lookup"]
    catalog = {item["name"]: item["description"] for item in data["deferred_catalog"]}
    assert set(catalog) == {"mcp_vault_read", "mcp_store_get"}
    assert "sk-live-abcdef0123456789" not in catalog["mcp_vault_read"]
    assert "[redacted]" in catalog["mcp_vault_read"]
    assert "execution/results/" not in catalog["mcp_store_get"]
    # Visibility is the Run's: capture_run is checked before any exposure read.
    assert port.calls == [("capture_run", SCOPE, run), ("tool_exposure", SCOPE, run)]


def test_p3_run_tools_route_without_a_recorded_plan(client):
    http, port = client
    run = uuid4()
    port.visible.add(run)
    port.stored[run] = {"rows": [], "plan": None}
    data = http.get(f"/api/execution-runs/{run}/tools").json()["data"]
    empty = {"deferred_by_pack": [], "deferred_total": 0, "truncated": 0}
    assert data == {
        "core": [],
        "deferred_hit": [],
        "deferred_catalog": [],
        "reason": "unrecorded",
        **empty,
    }

    port.stored[run] = {
        "rows": [("ask_user", "core", 0), ("read_file", "core", 0)],
        "plan": {
            "round": 0,
            "reason": "full",
            "core": ["ask_user", "read_file"],
            "deferred_hit": [],
            "deferred_catalog": [],
        },
    }
    data = http.get(f"/api/execution-runs/{run}/tools").json()["data"]
    assert data == {
        "core": ["ask_user", "read_file"],
        "deferred_hit": [],
        "deferred_catalog": [],
        "reason": "full",
        **empty,
    }


def test_p3_run_tools_route_large_catalog_is_names_only_with_pack_counts(client):
    http, port = client
    run = uuid4()
    port.visible.add(run)
    port.stored[run] = {
        "rows": [("ask_user", "core", 0)],
        "plan": {
            "round": 0,
            "reason": "threshold",
            "core": ["ask_user"],
            "deferred_hit": [],
            "deferred_total": 300,
            "deferred_by_pack": [{"pack": "mcp", "count": 300}],
            "catalog_digest": "a" * 64,
            "deferred_catalog": [{"name": "mcp_a"}, {"name": "mcp_b"}],
            "truncated": 298,
        },
    }
    data = http.get(f"/api/execution-runs/{run}/tools").json()["data"]
    assert data["deferred_catalog"] == [
        {"name": "mcp_a", "description": ""},
        {"name": "mcp_b", "description": ""},
    ]
    assert data["deferred_by_pack"] == [{"pack": "mcp", "count": 300}]
    assert (data["deferred_total"], data["truncated"]) == (300, 298)


def test_p3_run_tools_route_hides_runs_outside_the_scope(client):
    http, port = client
    response = http.get(f"/api/execution-runs/{uuid4()}/tools")
    assert response.status_code == 404
    assert response.json()["data"] == {"code": "not_found"}
    assert [call[0] for call in port.calls] == ["capture_run"]
