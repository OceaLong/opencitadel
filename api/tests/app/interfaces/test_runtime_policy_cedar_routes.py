"""Cedar policy administration routes: role gates, validation and simulate."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.domain.models.scope import Principal
from app.domain.models.user import GlobalRole
from app.domain.runtime_policy import cedar_revision_digest
from app.domain.services.policy.baseline import BASELINE_POLICY_TEXT, effective_policy_text
from app.interfaces.auth_dependencies import get_current_principal
from app.interfaces.endpoints.runtime_policy_routes import router
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.service_dependencies import get_runtime_policy_service
from tests.app.runtime_policy_cedar_support import READ_ONLY_TOOL, cedar_service

BASE = "/api/admin/runtime-policy/cedar"
CUSTOM_TEXT = '@id("custom.invoke")\npermit(principal, action, resource) when { context.stage == "invoke" };\n'


def _client(role: GlobalRole, user_id: str = "user-1"):
    service, repository, audit, publisher = cedar_service()
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router, prefix="/api")

    async def _principal() -> Principal:
        return Principal(user_id=user_id, global_role=role)

    async def _service():
        return service

    app.dependency_overrides[get_current_principal] = _principal
    app.dependency_overrides[get_runtime_policy_service] = _service
    return TestClient(app), repository, audit, publisher


def _publish_body(repository, text: str = CUSTOM_TEXT) -> dict:
    active = repository.active_execution
    return {
        "text": text,
        "note": "publish custom policy",
        "expected_head_version": active.head.version,
        "expected_active_revision_id": str(active.revision.id),
    }


def test_publish_cedar_creates_revision_and_updates_execution_digest() -> None:
    client, repository, audit, publisher = _client(GlobalRole.ADMIN)

    resp = client.post(f"{BASE}/revisions", json=_publish_body(repository))

    assert resp.status_code == 200, resp.text
    policy = resp.json()["data"]["revision"]["policy"]
    assert policy["governance"]["cedar_revision_digest"] == cedar_revision_digest(CUSTOM_TEXT)
    current = client.get(BASE).json()["data"]
    # The effective view: built-in baseline with the workspace text appended.
    effective = effective_policy_text(tiers="baseline", family="tool", workspace_text=CUSTOM_TEXT)
    # Editable workspace text and the read-only built-in + workspace composition.
    assert (current["source"], current["workspace_text"], current["effective_text"]) == (
        "published",
        CUSTOM_TEXT,
        effective,
    )
    assert current["digest"] == cedar_revision_digest(effective)
    assert publisher.calls == 1
    assert len(audit.logs) == 1


def test_publish_rejects_invalid_text_422_with_errors() -> None:
    client, repository, audit, _ = _client(GlobalRole.ADMIN)

    resp = client.post(
        f"{BASE}/revisions",
        json=_publish_body(repository, "permit(principal, action, resource);"),
    )

    assert resp.status_code == 422
    assert any("no @id" in message for message in resp.json()["data"]["errors"])
    assert repository.writes == 0
    assert audit.logs == []
    validated = client.post(f"{BASE}/validate", json={"text": CUSTOM_TEXT})
    assert validated.json()["data"] == {"valid": True, "errors": []}


def test_publish_rejects_workspace_id_colliding_with_builtin_422() -> None:
    client, repository, _, _ = _client(GlobalRole.ADMIN)
    colliding = '@id("baseline.invoke")\nforbid(principal, action, resource);\n'

    resp = client.post(f"{BASE}/revisions", json=_publish_body(repository, colliding))

    assert resp.status_code == 422
    assert resp.json()["data"]["errors"] == [
        "policy @id `baseline.invoke` collides with a built-in policy @id"
    ]
    assert repository.writes == 0


def test_publish_rejects_text_over_256kib() -> None:
    client, repository, _, _ = _client(GlobalRole.ADMIN)
    text = "// " + "x" * (256 * 1024) + "\n" + CUSTOM_TEXT

    resp = client.post(f"{BASE}/revisions", json=_publish_body(repository, text))

    assert resp.status_code == 422
    assert repository.writes == 0


def test_simulate_returns_decision_and_matched_ids_without_events() -> None:  # P4-A24
    client, repository, audit, publisher = _client(GlobalRole.ADMIN)
    subject = {"action": READ_ONLY_TOOL, "scope_type": "team", "team_id": "team-a"}

    resp = client.post(f"{BASE}/simulate", json=subject)

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["tier"] == "T0"
    assert data["matched_policy_ids"]
    assert data["outcome"] == "allow"
    assert data["self_approval_permitted"] is False
    # No event, audit row, revision write or outbound hint.
    assert audit.logs == []
    assert repository.writes == 0
    assert publisher.calls == 0


def test_auditor_can_read_but_not_publish() -> None:
    client, repository, _, _ = _client(GlobalRole.AUDITOR, "auditor-1")

    read = client.get(BASE)
    assert read.status_code == 200
    data = read.json()["data"]
    assert (data["workspace_text"], data["effective_text"]) == (None, BASELINE_POLICY_TEXT)

    for path, body in (
        ("revisions", _publish_body(repository)),
        ("validate", {"text": CUSTOM_TEXT}),
        ("simulate", {"action": READ_ONLY_TOOL}),
    ):
        assert client.post(f"{BASE}/{path}", json=body).status_code == 403
    assert repository.writes == 0


def test_member_cannot_read_policy_text_only_tier_and_reason() -> None:
    client, repository, audit, _ = _client(GlobalRole.USER, "member-1")

    resp = client.get(BASE)

    assert resp.status_code == 403
    assert "text" not in (resp.json().get("data") or {})
    assert [log.action for log in audit.logs] == ["runtime_policy.cedar.read_denied"]
    assert client.post(f"{BASE}/simulate", json={"action": READ_ONLY_TOOL}).status_code == 403
    assert client.post(f"{BASE}/revisions", json=_publish_body(repository)).status_code == 403
