"""P4-03 approval card: GET /approvals exposes the frozen card data.

``tier``, ``matched_policy_ids``, ``lineage`` and ``credential_scopes`` come from
what the approval request froze (projected from ``ApprovalRequested`` v3 / batch
subject v2), never from the current policy. Entries without a frozen preview
read ``none`` / ``None`` (previews: test_approval_routes_preview.py). Credential scopes carry
integration names and scope strings only: no layer can hold a credential value.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.application.ports.queries import ApprovalCredentialScope, ApprovalInboxEntry
from app.domain.execution.run import (
    ApprovalBatchSubjectV2,
    RequestApprovalPayloadV3,
)
from app.domain.execution.run import (
    ApprovalCredentialScope as FrozenCredentialScope,
)
from app.domain.models.scope import OwnerScope, Principal, WorkspaceContext
from app.domain.models.user import GlobalRole
from app.infrastructure.execution.postgres_run_projection import _credential_scopes
from app.interfaces.auth_dependencies import get_workspace_context
from app.interfaces.endpoints import approval_routes
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.service_dependencies import get_approval_inbox_service

SECRET = "AKIAABCDEFGHIJKLMNOP"


def _entry(**extra) -> ApprovalInboxEntry:
    run_id = uuid4()
    return ApprovalInboxEntry(
        approval_id=uuid4(),
        run_id=run_id,
        source_entity_type="session",
        source_entity_id="session-1",
        approval_kind="tool_effect",
        subject_activity_id=uuid4(),
        subject_label="rollback_release",
        risk_summary="irreversible rollback",
        status="pending",
        decision=None,
        decided_by_user_id=None,
        requested_at=datetime(2026, 12, 1, tzinfo=UTC),
        decided_at=None,
        owner_user_id="caller-1",
        **extra,
    )


def _client(entries) -> TestClient:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(approval_routes.inbox_router)

    async def ctx() -> WorkspaceContext:
        return WorkspaceContext(
            principal=Principal(user_id="caller-1", global_role=GlobalRole.USER),
            scope=OwnerScope.personal("caller-1"),
        )

    inbox = SimpleNamespace(list_approvals=AsyncMock(return_value=tuple(entries)))
    app.dependency_overrides[get_workspace_context] = ctx
    app.dependency_overrides[get_approval_inbox_service] = lambda: inbox
    return TestClient(app)


def _subject_fields(**extra) -> dict:
    return {
        "approval_id": str(uuid4()),
        "subject_activity_id": str(uuid4()),
        "subject_digest": None,
        "subject_label": "rollback_release",
        "risk_summary": "irreversible rollback",
        "approval_kind": "tool_effect",
        "tier": "T2",
        "policy_revision_digest": "sha256:" + "1" * 64,
        "policy_input_digest": "sha256:" + "2" * 64,
        **extra,
    }


async def test_inbox_item_exposes_tier_policy_hits_preview_lineage_credential_scopes():
    root = uuid4()
    entry = _entry(
        tier="T2",
        matched_policy_ids=("prod-rollback-needs-two", "baseline-effect"),
        lineage={"root_run_id": str(root), "parent_run_id": None, "delegation_id": None},
        credential_scopes=(ApprovalCredentialScope(integration_name="github", scope="repo:write"),),
        quorum_required=2,
        quorum_approvers=("admin-a",),
    )
    with _client([entry]) as client:
        resp = client.get("/approvals?status=pending")
    assert resp.status_code == 200, resp.text
    (item,) = resp.json()["data"]["items"]
    assert item["tier"] == "T2"
    assert item["matched_policy_ids"] == ["prod-rollback-needs-two", "baseline-effect"]
    assert item["lineage"] == {
        "root_run_id": str(root),
        "parent_run_id": None,
        "delegation_id": None,
    }
    assert item["credential_scopes"] == [{"integration_name": "github", "scope": "repo:write"}]
    # No preview frozen on this entry: the card says so explicitly.
    assert item["preview_status"] == "none"
    assert item["preview_summary"] is None
    # Task 10 fields are kept.
    assert item["quorum_progress"] == {"approvals": 1, "required": 2}


async def test_inbox_item_without_frozen_card_data_is_empty_not_recomputed():
    # A pre-Phase-4 approval: nothing frozen, nothing derived from current policy.
    with _client([_entry()]) as client:
        (item,) = client.get("/approvals").json()["data"]["items"]
    assert item["tier"] is None
    assert item["matched_policy_ids"] == []
    assert item["credential_scopes"] == []
    assert item["lineage"] is None
    assert (item["preview_status"], item["preview_summary"]) == ("none", None)


async def test_credential_scopes_never_include_values():
    # 1. The frozen request cannot carry a value: only {integration_name, scope}.
    scope = {"integration_name": "aws", "scope": "s3:read"}
    frozen = RequestApprovalPayloadV3.model_validate(
        {**_subject_fields(), "credential_scopes": [scope]}
    )
    assert frozen.credential_scopes == (FrozenCredentialScope(**scope),)
    for leaked in ({**scope, "value": SECRET}, {**scope, "secret": SECRET}):
        with pytest.raises(ValidationError):
            RequestApprovalPayloadV3.model_validate(
                {**_subject_fields(), "credential_scopes": [leaked]}
            )
        with pytest.raises(ValidationError):
            ApprovalBatchSubjectV2.model_validate(
                {**_subject_fields(), "credential_scopes": [leaked]}
            )
    # Older payloads upcast to an empty list, never to a value.
    assert RequestApprovalPayloadV3.model_validate(_subject_fields()).credential_scopes == ()

    # 2. A projected row is re-read as names only: extra keys and non-string
    # entries are dropped.
    stored = [
        {"integration_name": "aws", "scope": "s3:read", "value": SECRET},
        {"integration_name": "db", "scope": {"password": SECRET}},
        "github:" + SECRET,
    ]
    read = _credential_scopes(stored)
    assert read == (ApprovalCredentialScope(integration_name="aws", scope="s3:read"),)

    # 3. The response model has exactly the two fields.
    assert set(approval_routes.ApprovalCredentialScopeView.model_fields) == {
        "integration_name",
        "scope",
    }
    with _client([_entry(credential_scopes=read)]) as client:
        resp = client.get("/approvals")
    assert resp.status_code == 200, resp.text
    (item,) = resp.json()["data"]["items"]
    assert item["credential_scopes"] == [{"integration_name": "aws", "scope": "s3:read"}]
    assert SECRET not in resp.text
