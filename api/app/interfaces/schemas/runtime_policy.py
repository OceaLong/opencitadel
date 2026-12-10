"""Closed request and response schemas for Runtime Policy administration."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.application.services.runtime_policy_service import CurrentCedarPolicy
from app.domain.runtime_policy import (
    ActiveExecutionPolicy,
    ActiveOperationsPolicy,
    ExecutionPolicy,
    ExecutionPolicyRevision,
    OperationsPolicy,
    OperationsPolicyRevision,
    RuntimePolicyHead,
)
from app.domain.services.policy.model import PolicyDecision


class _ClosedModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _MutationRequest(_ClosedModel):
    expected_head_version: int = Field(ge=1)
    expected_active_revision_id: UUID
    note: str = Field(min_length=1, max_length=1_000)

    @field_validator("note")
    @classmethod
    def normalize_note(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("note must not be blank")
        return normalized


class CreateExecutionPolicyRevisionRequest(_MutationRequest):
    policy: ExecutionPolicy


class CreateOperationsPolicyRevisionRequest(_MutationRequest):
    policy: OperationsPolicy


class RestorePolicyRevisionRequest(_MutationRequest):
    pass


class RuntimePolicyHeadResponse(_ClosedModel):
    id: str
    version: int
    execution_revision_id: UUID
    operations_revision_id: UUID
    updated_by: str
    updated_at: datetime

    @classmethod
    def from_domain(cls, head: RuntimePolicyHead) -> RuntimePolicyHeadResponse:
        return cls.model_validate(head.model_dump(mode="python"))


class ExecutionPolicyRevisionResponse(_ClosedModel):
    id: UUID
    sequence: int
    schema_version: int
    policy: ExecutionPolicy
    digest: str
    created_by: str
    note: str
    restored_from_id: UUID | None
    created_at: datetime

    @classmethod
    def from_domain(
        cls,
        revision: ExecutionPolicyRevision,
    ) -> ExecutionPolicyRevisionResponse:
        return cls.model_validate(revision.model_dump(mode="python"))


class OperationsPolicyRevisionResponse(_ClosedModel):
    id: UUID
    sequence: int
    schema_version: int
    policy: OperationsPolicy
    digest: str
    created_by: str
    note: str
    restored_from_id: UUID | None
    created_at: datetime

    @classmethod
    def from_domain(
        cls,
        revision: OperationsPolicyRevision,
    ) -> OperationsPolicyRevisionResponse:
        return cls.model_validate(revision.model_dump(mode="python"))


class ActiveExecutionPolicyResponse(_ClosedModel):
    head: RuntimePolicyHeadResponse
    revision: ExecutionPolicyRevisionResponse

    @classmethod
    def from_domain(cls, active: ActiveExecutionPolicy) -> ActiveExecutionPolicyResponse:
        return cls(
            head=RuntimePolicyHeadResponse.from_domain(active.head),
            revision=ExecutionPolicyRevisionResponse.from_domain(active.revision),
        )


class ActiveOperationsPolicyResponse(_ClosedModel):
    head: RuntimePolicyHeadResponse
    revision: OperationsPolicyRevisionResponse

    @classmethod
    def from_domain(cls, active: ActiveOperationsPolicy) -> ActiveOperationsPolicyResponse:
        return cls(
            head=RuntimePolicyHeadResponse.from_domain(active.head),
            revision=OperationsPolicyRevisionResponse.from_domain(active.revision),
        )


class ExecutionPolicyRevisionListResponse(_ClosedModel):
    items: list[ExecutionPolicyRevisionResponse]
    limit: int
    offset: int


class OperationsPolicyRevisionListResponse(_ClosedModel):
    items: list[OperationsPolicyRevisionResponse]
    limit: int
    offset: int


class CedarPolicyTextRequest(_ClosedModel):
    # Byte limit (256 KiB) and syntax are enforced by validation, which reports
    # them as structured errors rather than a request-shape failure.
    text: str


class PublishCedarPolicyRequest(_MutationRequest):
    text: str


class CedarValidationResponse(_ClosedModel):
    valid: bool
    errors: list[str]


class CurrentCedarPolicyResponse(_ClosedModel):
    source: Literal["builtin", "published"]
    tiers: Literal["baseline", "template"]
    # Editable published workspace text; null while only the built-in text applies.
    workspace_text: str | None
    # Read-only: built-in text of ``tiers`` followed by the workspace text.
    effective_text: str
    digest: str
    schema_digest: str
    created_by: str | None
    note: str | None
    created_at: datetime | None

    @classmethod
    def from_domain(cls, current: CurrentCedarPolicy) -> CurrentCedarPolicyResponse:
        revision = current.revision
        return cls(
            source=current.source,
            tiers=current.tiers,
            workspace_text=current.workspace_text,
            effective_text=current.effective_text,
            digest=current.digest,
            schema_digest=current.schema_digest,
            created_by=revision.created_by if revision else None,
            note=revision.note if revision else None,
            created_at=revision.created_at if revision else None,
        )


class PolicyDecisionResponse(_ClosedModel):
    outcome: Literal["allow", "require_approval", "deny"]
    tier: Literal["T0", "T1", "T2", "T3"]
    reason: str | None
    matched_policy_ids: list[str]
    policy_revision_digest: str
    policy_input_digest: str
    self_approval_permitted: bool
    tier_bumped_by_safety: bool

    @classmethod
    def from_domain(cls, decision: PolicyDecision) -> PolicyDecisionResponse:
        return cls.model_validate(decision.model_dump(mode="json"))


__all__ = [
    "ActiveExecutionPolicyResponse",
    "ActiveOperationsPolicyResponse",
    "CedarPolicyTextRequest",
    "CedarValidationResponse",
    "CreateExecutionPolicyRevisionRequest",
    "CreateOperationsPolicyRevisionRequest",
    "CurrentCedarPolicyResponse",
    "ExecutionPolicyRevisionListResponse",
    "ExecutionPolicyRevisionResponse",
    "OperationsPolicyRevisionListResponse",
    "OperationsPolicyRevisionResponse",
    "PolicyDecisionResponse",
    "PublishCedarPolicyRequest",
    "RestorePolicyRevisionRequest",
    "RuntimePolicyHeadResponse",
]
