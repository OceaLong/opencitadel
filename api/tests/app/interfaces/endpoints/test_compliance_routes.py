"""Route-level RBAC coverage for the auditor governance profile API.

App-building pattern mirrors
tests/app/interfaces/endpoints/test_resource_build_routes.py: a bare
FastAPI app with the real router mounted and only the auth/service
dependencies overridden, exercised through TestClient.
"""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.domain.errors import ForbiddenError, NotFoundError
from app.domain.models.scope import OwnerScope, Principal, WorkspaceContext
from app.domain.models.user import GlobalRole
from app.interfaces.auth_dependencies import get_workspace_context, require_auditor_or_admin
from app.interfaces.endpoints import compliance_routes
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.service_dependencies import get_governance_profile_service


class _FakeGovernanceProfileService:
    """Scope-aware stub: only 'session-1' inside team-1 resolves."""

    def __init__(self):
        self.calls: list[tuple[str, OwnerScope]] = []

    async def build_profile(self, session_id: str, scope: OwnerScope | None = None):
        self.calls.append((session_id, scope))
        # The endpoint now passes scope=None so auditors/admins can read any
        # session's evidence cross-owner. Previously the caller's personal
        # ctx.scope was forwarded and every cross-owner session returned 404.
        if scope is not None:
            raise AssertionError("governance profile must be read cross-owner (scope=None)")
        if session_id != "session-1":
            raise NotFoundError("session not found")
        return {
            "session": {"id": session_id, "status": "completed"},
            "chain": {"verified": True, "checked_entries": 2},
            "approvals": [],
            "gate_hits": [],
            "checkpoints": [],
            "terminal": {"status": "completed", "reached_at": "2026-08-04T00:00:00Z"},
        }


async def _deny_auditor_gate():
    raise ForbiddenError("需要管理员或审计员权限")


def _app(service, *, role: GlobalRole, allow: bool) -> FastAPI:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(compliance_routes.router)

    async def ctx() -> WorkspaceContext:
        principal = Principal(user_id="caller-1", global_role=role)
        return WorkspaceContext(
            principal=principal,
            scope=OwnerScope.team("caller-1", "team-1"),
        )

    async def allow_gate() -> Principal:
        return Principal(user_id="caller-1", global_role=role)

    app.dependency_overrides[get_workspace_context] = ctx
    app.dependency_overrides[require_auditor_or_admin] = allow_gate if allow else _deny_auditor_gate
    app.dependency_overrides[get_governance_profile_service] = lambda: service
    return app


def test_auditor_can_get_governance_profile():
    service = _FakeGovernanceProfileService()
    app = _app(service, role=GlobalRole.AUDITOR, allow=True)

    with TestClient(app) as client:
        response = client.get("/admin/governance/sessions/session-1/profile")

    assert response.status_code == 200
    body = response.json()
    assert body["data"]["session"]["id"] == "session-1"
    assert body["data"]["chain"]["verified"] is True


def test_non_admin_user_is_forbidden():
    service = _FakeGovernanceProfileService()
    app = _app(service, role=GlobalRole.USER, allow=False)

    with TestClient(app) as client:
        response = client.get("/admin/governance/sessions/session-1/profile")

    assert response.status_code == 403
    assert service.calls == []


def test_cross_tenant_session_returns_not_found():
    service = _FakeGovernanceProfileService()
    app = _app(service, role=GlobalRole.ADMIN, allow=True)

    with TestClient(app) as client:
        response = client.get("/admin/governance/sessions/other-team-session/profile")

    assert response.status_code == 404


class _FakeEvidenceService:
    def __init__(self, *, error: Exception | None = None):
        self.calls: list[tuple[str, bool, bool]] = []
        self.error = error

    async def build_session_evidence_package_with_summary(
        self, session_id, *, include_content, anchor
    ):
        self.calls.append((session_id, include_content, anchor))
        if self.error is not None:
            raise self.error
        return b"PK-package", {
            "package_sha256": "f" * 64,
            "content_bytes": 42 if include_content else 0,
            "content_truncated": include_content,
        }


class _FakeAuditService:
    def __init__(self, *, fail: bool = False):
        self.records = []
        self.fail = fail

    async def record(self, log):
        if self.fail:
            raise RuntimeError("audit chain unavailable")
        self.records.append(log)


def _evidence_app(service, audit, *, role: GlobalRole, allow: bool) -> FastAPI:
    from app.interfaces.service_dependencies import get_audit_service, get_evidence_service

    app = _app(_FakeGovernanceProfileService(), role=role, allow=allow)
    app.dependency_overrides[get_evidence_service] = lambda: service
    app.dependency_overrides[get_audit_service] = lambda: audit
    return app


def test_evidence_export_with_content_is_audited_with_flags():
    service, audit = _FakeEvidenceService(), _FakeAuditService()
    app = _evidence_app(service, audit, role=GlobalRole.AUDITOR, allow=True)

    with TestClient(app) as client:
        response = client.get(
            "/admin/evidence/sessions/session-1/package",
            params={"include_content": "true", "anchor": "true"},
        )

    assert response.status_code == 200
    assert response.content == b"PK-package"
    assert service.calls == [("session-1", True, True)]
    [log] = audit.records
    assert (log.action, log.actor_user_id, log.resource_id) == (
        "evidence.package.export",
        "caller-1",
        "session-1",
    )
    assert log.metadata == {
        "outcome": "exported",
        "include_content": True,
        "anchor": True,
        "package_sha256": "f" * 64,
        "content_bytes": 42,
        "content_truncated": True,
    }


def test_evidence_export_defaults_exclude_content():
    service, audit = _FakeEvidenceService(), _FakeAuditService()
    app = _evidence_app(service, audit, role=GlobalRole.ADMIN, allow=True)

    with TestClient(app) as client:
        response = client.get("/admin/evidence/sessions/session-1/package")

    assert response.status_code == 200
    assert service.calls == [("session-1", False, False)]
    assert audit.records[0].metadata["include_content"] is False


def test_evidence_export_forbidden_for_regular_user():
    service, audit = _FakeEvidenceService(), _FakeAuditService()
    app = _evidence_app(service, audit, role=GlobalRole.USER, allow=False)

    with TestClient(app) as client:
        response = client.get(
            "/admin/evidence/sessions/session-1/package", params={"include_content": "true"}
        )

    assert response.status_code == 403
    assert service.calls == []
    assert audit.records == []


def test_evidence_export_not_served_when_audit_fails():
    service, audit = _FakeEvidenceService(), _FakeAuditService(fail=True)
    app = _evidence_app(service, audit, role=GlobalRole.AUDITOR, allow=True)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(
            "/admin/evidence/sessions/session-1/package", params={"include_content": "true"}
        )

    assert response.status_code == 500
    assert b"PK-package" not in response.content


def test_evidence_export_missing_session_is_404_and_audited():
    from app.application.services.evidence_service import EvidenceSessionNotFoundError

    service = _FakeEvidenceService(error=EvidenceSessionNotFoundError("会话[x]不存在"))
    audit = _FakeAuditService()
    app = _evidence_app(service, audit, role=GlobalRole.AUDITOR, allow=True)

    with TestClient(app) as client:
        response = client.get(
            "/admin/evidence/sessions/missing/package", params={"include_content": "true"}
        )

    assert response.status_code == 404
    [log] = audit.records
    assert log.metadata == {"outcome": "not_found", "include_content": True, "anchor": False}


def test_evidence_export_internal_error_is_500_without_detail_and_audited():
    service = _FakeEvidenceService(error=ValueError("formal Run projection integrity mismatch"))
    audit = _FakeAuditService()
    app = _evidence_app(service, audit, role=GlobalRole.ADMIN, allow=True)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/admin/evidence/sessions/session-1/package")

    assert response.status_code == 500
    assert "integrity" not in response.text
    assert [log.metadata["outcome"] for log in audit.records] == ["failed"]
