"""Persistence-agnostic read models and query capabilities."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID

from app.application.execution.public_projection import PublicEventPage
from app.domain.execution.run import RunStatus
from app.domain.models.audit_log import AuditLog
from app.domain.models.scope import OwnerScope

UsageBreakdownDimension = Literal["model", "user", "team", "agent"]


@dataclass(frozen=True)
class AuditCountPoint:
    key: str
    count: int


@dataclass(frozen=True)
class AuditSummary:
    by_day: tuple[AuditCountPoint, ...]
    by_action: tuple[AuditCountPoint, ...]


@dataclass(frozen=True)
class ComplianceEvidenceSnapshot:
    audit_count: int
    operator_scope_count: int
    operator_sessions: int
    auth_event_count: int
    role_distribution: dict[str, int]
    inference_endpoint_hosts: tuple[str, ...]
    evidence_export_count: int
    admin_action_count: int
    redaction_sample_logs: tuple[AuditLog, ...]
    timestamp_chain_logs: tuple[AuditLog, ...]


@dataclass(frozen=True)
class EvidenceSession:
    session_id: str
    title: str
    owner_user_id: str | None
    team_id: str | None
    operator_scope: str | None
    status: str
    updated_at: datetime | None


@dataclass(frozen=True)
class QuotaUsageSnapshot:
    daily_sessions: int
    monthly_tokens: int
    storage_bytes: int


@dataclass(frozen=True)
class UsageSummary:
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached_tokens: int
    call_count: int


@dataclass(frozen=True)
class UsageTimePoint:
    date: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached_tokens: int
    call_count: int


@dataclass(frozen=True)
class UsageBreakdownRow:
    key: str
    total_tokens: int
    call_count: int


@dataclass(frozen=True)
class PatrolRetentionResult:
    runs_deleted: int
    findings_deleted: int
    evidence_refs_purged: int


@dataclass(frozen=True)
class ResourceBuildView:
    build_id: str
    run_id: UUID
    resource_kind: str
    resource_id: str
    status: RunStatus
    phase: str | None
    progress: int
    active_version_id: str | None
    candidate_version_id: str
    failure_code: str | None
    created_at: datetime
    updated_at: datetime
    terminal_at: datetime | None


@dataclass(frozen=True)
class ApprovalCredentialScope:
    """An integration credential an approved call would use: names only, never a value."""

    integration_name: str
    scope: str


@dataclass(frozen=True)
class ApprovalInboxEntry:
    """One projected approval for a reviewer's inbox."""

    approval_id: UUID
    run_id: UUID
    source_entity_type: str
    source_entity_id: str
    approval_kind: str
    subject_activity_id: UUID
    subject_label: str
    risk_summary: str
    status: str
    decision: str | None
    decided_by_user_id: str | None
    requested_at: datetime
    decided_at: datetime | None
    # Approval batch (P3-02); None for single approvals and pre-batch rows.
    batch_id: UUID | None = None
    invocation_id: UUID | None = None
    subject_digest: str | None = None
    # {root_run_id, parent_run_id, delegation_id} as strings (or None), from the
    # requesting Run; None when the row predates lineage projection.
    lineage: dict[str, str | None] | None = None
    # The parent's delegation brief when a delegated child Run requested the
    # approval (P3-07); None for root Runs.
    brief: str | None = None
    # Workspace of the approval (exactly one is set on projected rows).
    team_id: str | None = None
    owner_user_id: str | None = None
    # Frozen policy decision the request was issued under (Phase 4); None on
    # approvals requested before it was recorded.
    tier: str | None = None
    self_approval_permitted: bool | None = None
    # T2 quorum (P4-A06): approvals the request needs (None on rows projected
    # before it was recorded: one) and the approvals counted so far, in vote
    # order, while it is pending.
    quorum_required: int | None = None
    quorum_approvers: tuple[str, ...] = ()
    # Approval card (Phase 4), frozen on the request: the policy ids the
    # PolicyDecision matched and the credential scopes the call would use.
    matched_policy_ids: tuple[str, ...] = ()
    credential_scopes: tuple[ApprovalCredentialScope, ...] = ()
    # Tool preview frozen on the request (P4-04); "none" on rows without one.
    # "changed": a ready preview re-approving an intent whose send found the
    # previously approved preview changed (decision ⑪).
    preview_status: str = "none"
    preview_summary: str | None = None


@dataclass(frozen=True)
class RunHistoryEntry:
    """One projected execution Run for a source entity's run history."""

    run_id: UUID
    family: str
    status: RunStatus
    created_at: datetime
    updated_at: datetime
    terminal_at: datetime | None
    failure_code: str | None


@runtime_checkable
class AuditSummaryQueryPort(Protocol):
    async def summarize(
        self,
        *,
        start_at: datetime | None,
        end_at: datetime | None,
    ) -> AuditSummary: ...


@runtime_checkable
class ComplianceEvidenceQueryPort(Protocol):
    async def collect(
        self,
        *,
        start_at: datetime | None,
        end_at: datetime | None,
    ) -> ComplianceEvidenceSnapshot: ...


@runtime_checkable
class EvidenceSessionQueryPort(Protocol):
    async def list_sessions(self, *, limit: int, offset: int) -> tuple[EvidenceSession, ...]: ...


@runtime_checkable
class QuotaUsageQueryPort(Protocol):
    async def snapshot(
        self,
        *,
        user_id: str,
        session_since: datetime,
        token_since: datetime,
    ) -> QuotaUsageSnapshot: ...


@runtime_checkable
class UsageQueryPort(Protocol):
    async def aggregate(
        self,
        *,
        owner_user_id: str | None,
        team_id: str | None,
        start_at: datetime | None,
        end_at: datetime | None,
    ) -> UsageSummary: ...

    async def timeseries(
        self,
        *,
        owner_user_id: str | None,
        team_id: str | None,
        start_at: datetime | None,
        end_at: datetime | None,
    ) -> tuple[UsageTimePoint, ...]: ...

    async def breakdown(
        self,
        *,
        dimension: UsageBreakdownDimension,
        owner_user_id: str | None,
        team_id: str | None,
        start_at: datetime | None,
        end_at: datetime | None,
        limit: int,
    ) -> tuple[UsageBreakdownRow, ...]: ...


@runtime_checkable
class PatrolRetentionStorePort(Protocol):
    async def cleanup(
        self,
        *,
        run_cutoff: datetime,
        finding_cutoff: datetime,
        evidence_cutoff: datetime,
        limit: int,
    ) -> PatrolRetentionResult: ...


@runtime_checkable
class RunProjectionPort(Protocol):
    async def latest_active_run_id(
        self,
        *,
        source_entity_type: str,
        source_entity_id: str,
        owner_scope: OwnerScope,
    ) -> UUID | None: ...

    async def run_id_for_pending_approval(
        self,
        *,
        approval_id: UUID,
        owner_scope: OwnerScope,
    ) -> UUID | None: ...

    async def pending_approvals_for_batch(
        self,
        *,
        batch_id: UUID,
        owner_scope: OwnerScope,
    ) -> tuple[ApprovalInboxEntry, ...]: ...

    async def pending_approval(
        self,
        *,
        approval_id: UUID,
        owner_scope: OwnerScope,
    ) -> ApprovalInboxEntry | None: ...

    async def execution_policy_revision_id(
        self,
        *,
        run_id: UUID,
        owner_scope: OwnerScope,
    ) -> UUID | None: ...

    async def status_for_run(
        self,
        *,
        run_id: UUID,
        owner_scope: OwnerScope,
    ) -> RunStatus | None: ...

    async def approval_stats(self, since: datetime) -> dict[str, Any]: ...

    async def list_approvals(
        self,
        *,
        owner_scope: OwnerScope,
        status: str | None,
        limit: int,
        offset: int,
        group_by: str | None = None,
    ) -> tuple[ApprovalInboxEntry, ...]: ...

    async def execution_metrics(
        self,
        *,
        start_at: datetime | None,
        end_at: datetime | None,
    ) -> dict[str, int]: ...

    async def governance_daily(self, since: datetime) -> list[dict[str, Any]]: ...

    async def source_governance(
        self,
        *,
        source_entity_type: str,
        source_entity_id: str,
        owner_scope: OwnerScope | None,
    ) -> dict[str, Any]: ...

    async def list_runs_for_source(
        self,
        *,
        source_entity_type: str,
        source_entity_id: str,
        owner_scope: OwnerScope,
        limit: int,
        offset: int,
    ) -> tuple[RunHistoryEntry, ...]: ...

    async def resource_build(
        self,
        *,
        build_id: str,
        owner_scope: OwnerScope,
    ) -> ResourceBuildView | None: ...


@runtime_checkable
class PublicProjectionPort(Protocol):
    async def list_events(
        self,
        *,
        source_entity_type: str,
        source_entity_id: str,
        owner_scope: OwnerScope,
        run_id: UUID | None = None,
        after: str | None = None,
        before: str | None = None,
        latest: bool = False,
        limit: int = 100,
    ) -> PublicEventPage: ...


@dataclass(frozen=True)
class ProjectionScopeLag:
    """Per owner-scope formal-projection lag (D13/K4-3 status endpoint)."""

    owner_scope_key: str
    head_position: int
    checkpoint_position: int
    lag: int


@dataclass(frozen=True)
class PoisonedScopeEntry:
    """One quarantined (or rebuilding) projection scope for operators."""

    owner_scope_key: str
    reason: str
    last_error: str
    failure_count: int
    rebuilding: bool
    first_seen_at: datetime
    last_seen_at: datetime


@runtime_checkable
class ExecutionProjectionStatusPort(Protocol):
    """Admin observability over the formal projection (lag + quarantine)."""

    async def scope_lags(self, *, limit: int = 100) -> tuple[ProjectionScopeLag, ...]: ...

    async def poisoned_scopes(self) -> tuple[PoisonedScopeEntry, ...]: ...

    async def poisoned_runs(self) -> list[dict]: ...

    async def recovery_requests(self) -> list[dict]: ...

    async def request_recovery(self, *, scope_key: str, actor: str, reason: str) -> str: ...
