"""GET /admin/observability: admin-only OTLP status, honest about what this process knows."""

from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.domain.models.scope import Principal
from app.domain.models.user import GlobalRole
from app.infrastructure.observability.genai_exporter import ExporterStatus
from app.interfaces.auth_context import set_principal
from app.interfaces.auth_dependencies import get_current_principal
from app.interfaces.endpoints import observability_admin_routes as routes
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.service_dependencies import require_api_runtime


def _client(*, exporter_status, admin=True, **settings) -> TestClient:
    base = {
        "otel_enabled": True,
        "otel_exporter_endpoint": "http://user:secret@collector.internal:4317/path?token=x",
        "otel_capture_content": "redacted_preview",
        "metrics_token": "scrape-token",
    }
    base.update(settings)
    app = FastAPI()
    register_exception_handlers(app)
    principal = Principal(user_id="u1", global_role=GlobalRole.ADMIN if admin else GlobalRole.USER)

    async def _principal():
        set_principal(principal)
        return principal

    app.include_router(routes.router, prefix="/api", dependencies=[Depends(_principal)])

    # The real require_admin gate runs; it reads the principal bound here.
    app.dependency_overrides[get_current_principal] = _principal
    app.dependency_overrides[require_api_runtime] = lambda: SimpleNamespace(
        settings=SimpleNamespace(**base)
    )
    app.dependency_overrides[routes.get_exporter_status] = lambda: exporter_status
    return TestClient(app)


def test_admin_observability_reports_exporter_errors():
    status = ExporterStatus(
        enabled=True,
        exported_total=3,
        deduped_total=1,
        errors_total=2,
        last_error="collector unreachable",
        last_error_at=datetime(2026, 11, 3, tzinfo=UTC),
    )
    with _client(exporter_status=status) as client:
        body = client.get("/api/admin/observability").json()["data"]
    assert body["exporter"]["errors_total"] >= 1
    assert body["exporter"]["last_error"]
    assert body["exporter"]["in_process"] is True
    assert body["otel_enabled"] is True
    assert body["capture_content"] == "redacted_preview"
    assert body["metrics_endpoint_enabled"] is True
    # Only the host is exposed: no credentials, path, or query.
    assert body["exporter_endpoint_host"] == "collector.internal:4317"
    assert "secret" not in str(body)


def test_exporter_not_in_api_process_is_reported_explicitly():
    with _client(
        exporter_status=None, otel_exporter_endpoint="", metrics_token="", otel_enabled=False
    ) as client:
        body = client.get("/api/admin/observability").json()["data"]
    assert body["exporter"]["in_process"] is False
    assert body["exporter"]["errors_total"] == 0
    assert body["exporter_endpoint_host"] == ""
    assert body["metrics_endpoint_enabled"] is False


def test_non_admin_is_forbidden():
    with _client(exporter_status=None, admin=False) as client:
        assert client.get("/api/admin/observability").status_code == 403
