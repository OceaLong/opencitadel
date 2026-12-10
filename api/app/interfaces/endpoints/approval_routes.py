"""Explicit human decisions for durable execution approvals.

A decision by an actor who may not decide the approval (approver groups,
self-approval ban, auditors) is refused with 403 and its eligibility code in
``data.code`` (``ApprovalForbidden``); nothing is written or audited as a
decision. An accepted decision's audit entry is written by ``AgentService`` in
the decision's own transaction (audit outbox), never separately here.

``service_router`` is the service-key decision route (scope
``approvals:decide``). It takes the same ``AgentService`` path -- approver
lock, ``ApprovalDecisionGate`` eligibility, atomic audit -- in the key's own
workspace, with the key deciding as its own identity ``service_key:<id>``
(command actor and audit actor). Decision ⑦: a key may decide only a T0/T1
approval that needs one approver (never a T2 quorum or a T3, nor a
clarification), only in its bound team or its owner's personal workspace, and
with its owner's standing -- a key created by the Run's requester counts as
the requester. Anything else is refused ``APPROVER_NOT_ELIGIBLE`` with a
typed ``data.reason`` (``SERVICE_KEY_*``). The key must declare
``approvals:decide`` explicitly (a ``legacy_full`` key has no approval power),
and it is re-read share-locked in the deciding transaction, so a revocation
committed first refuses the decision (``SERVICE_KEY_REVOKED``).
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from app.application.services.agent_service import AgentService, BatchDecisionInput
from app.application.services.approval_inbox_service import ApprovalInboxService
from app.domain.errors import NotFoundError
from app.domain.models.scope import Principal, WorkspaceContext
from app.interfaces.auth_dependencies import (
    ServiceKeyContext,
    get_workspace_context,
    require_declared_service_scope,
    require_non_auditor,
)
from app.interfaces.client_ip import get_client_ip
from app.interfaces.schemas import Response
from app.interfaces.schemas.session import (
    BatchDecisionResult,
    DecideApprovalBatchRequest,
    DecideApprovalBatchResponse,
    DecideApprovalRequest,
    DecideApprovalResponse,
)
from app.interfaces.service_dependencies import (
    get_agent_service,
    get_approval_inbox_service,
)

router = APIRouter(prefix="/approval-batches", tags=["执行审批"])
inbox_router = APIRouter(prefix="/approvals", tags=["执行审批"])
service_router = APIRouter(prefix="/service/approval-batches", tags=["执行审批"])
# Approval power is never implied by ``legacy_full``: the scope must be declared.
_require_approvals_decide = require_declared_service_scope("approvals:decide")

ApprovalStatus = Literal[
    "pending", "approved", "rejected", "declined_with_feedback", "cancelled", "expired"
]


class ApprovalLineage(BaseModel):
    root_run_id: UUID
    parent_run_id: UUID | None = None
    delegation_id: UUID | None = None


class ApprovalBrief(BaseModel):
    """The parent's delegation brief of a delegated child Run's approval (P3-07)."""

    summary: str


class ApprovalQuorumProgressView(BaseModel):
    """A T2 approval's counted approvals against its quorum (``approvals`` of ``required``)."""

    approvals: int
    required: int


class ApprovalCredentialScopeView(BaseModel):
    """An integration credential the approved call would use: names only, never a value."""

    integration_name: str
    scope: str


ApprovalPreviewStatus = Literal["ready", "preview_unavailable", "none"]


class ApprovalInboxItem(BaseModel):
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
    # Approval batch (P3-02): items sharing batch_id are decided together.
    batch_id: UUID | None = None
    invocation_id: UUID | None = None
    # The digest the reviewer saw; sent back as expected_subject_digest.
    subject_digest: str | None = None
    lineage: ApprovalLineage | None = None
    brief: ApprovalBrief | None = None
    # Frozen policy tier of the request (Phase 4); None before it was recorded.
    tier: Literal["T0", "T1", "T2", "T3"] | None = None
    # Set while a request needing several approvals (T2 quorum) is pending.
    quorum_progress: ApprovalQuorumProgressView | None = None
    # Approval card (Phase 4), all frozen on the request: the policy ids the
    # PolicyDecision matched, the tool preview (P4-04: ready with its summary,
    # preview_unavailable, or none) and the credential scopes the call would use.
    matched_policy_ids: list[str] = []
    preview_summary: str | None = None
    preview_status: ApprovalPreviewStatus = "none"
    # The preview changed since a previous approval of this same intent, whose
    # send was stopped and superseded (decision ⑪); the preview is ready.
    preview_changed: bool = False
    credential_scopes: list[ApprovalCredentialScopeView] = []


class ApprovalInboxResponse(BaseModel):
    items: list[ApprovalInboxItem]
    limit: int
    offset: int


def _quorum_progress(entry) -> ApprovalQuorumProgressView | None:
    """Counted votes of a pending T2; None once it is decided, expired or cancelled."""
    if entry.status != "pending" or (entry.quorum_required or 1) <= 1:
        return None
    return ApprovalQuorumProgressView(
        approvals=len(entry.quorum_approvers), required=entry.quorum_required
    )


@inbox_router.get("", response_model=Response[ApprovalInboxResponse])
async def list_approvals(
    status: ApprovalStatus | None = Query(
        default=None,
        description="按审批状态过滤；缺省返回全部状态",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    group_by: Literal["root_run"] | None = Query(
        default=None,
        description="root_run：同一根 Run（含其委派子 Run）的审批相邻，按各组最新请求排序",
    ),
    ctx: WorkspaceContext = Depends(get_workspace_context),
    inbox_service: ApprovalInboxService = Depends(get_approval_inbox_service),
) -> Response[ApprovalInboxResponse]:
    entries = await inbox_service.list_approvals(
        owner_scope=ctx.scope,
        status=status,
        limit=limit,
        offset=offset,
        group_by=group_by,
    )
    return Response.success(
        ApprovalInboxResponse(
            items=[
                ApprovalInboxItem(
                    approval_id=entry.approval_id,
                    run_id=entry.run_id,
                    source_entity_type=entry.source_entity_type,
                    source_entity_id=entry.source_entity_id,
                    approval_kind=entry.approval_kind,
                    subject_activity_id=entry.subject_activity_id,
                    subject_label=entry.subject_label,
                    risk_summary=entry.risk_summary,
                    status=entry.status,
                    decision=entry.decision,
                    decided_by_user_id=entry.decided_by_user_id,
                    requested_at=entry.requested_at,
                    decided_at=entry.decided_at,
                    batch_id=entry.batch_id,
                    invocation_id=entry.invocation_id,
                    subject_digest=entry.subject_digest,
                    lineage=(
                        ApprovalLineage.model_validate(entry.lineage)
                        if entry.lineage is not None
                        else None
                    ),
                    brief=(
                        ApprovalBrief(summary=entry.brief)
                        if getattr(entry, "brief", None)
                        else None
                    ),
                    tier=entry.tier,
                    quorum_progress=_quorum_progress(entry),
                    matched_policy_ids=list(entry.matched_policy_ids),
                    credential_scopes=[
                        ApprovalCredentialScopeView(
                            integration_name=item.integration_name, scope=item.scope
                        )
                        for item in entry.credential_scopes
                    ],
                    preview_status="ready"
                    if entry.preview_status == "changed"
                    else entry.preview_status
                    if entry.preview_status in {"ready", "preview_unavailable", "none"}
                    else "none",
                    preview_changed=entry.preview_status == "changed",
                    preview_summary=entry.preview_summary,
                )
                for entry in entries
            ],
            limit=limit,
            offset=offset,
        )
    )


@router.post(
    "/{approval_id}/commands/decide",
    response_model=Response[DecideApprovalResponse],
)
async def decide_approval(
    approval_id: UUID,
    body: DecideApprovalRequest,
    request: Request,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    _write_guard: Principal = Depends(require_non_auditor),
    agent_service: AgentService = Depends(get_agent_service),
) -> Response[DecideApprovalResponse]:
    try:
        run_id = await agent_service.decide_approval(
            approval_id=approval_id,
            owner_scope=ctx.scope,
            decision=body.decision,
            principal=ctx.principal,
            feedback=body.feedback,
            actor_ip=get_client_ip(request),
        )
    except ValueError as error:
        raise NotFoundError(str(error)) from error
    return Response.success(
        DecideApprovalResponse(
            run_id=run_id,
            approval_id=approval_id,
            decision=body.decision,
        )
    )


@router.post(
    "/{batch_id}/commands/decide-batch",
    response_model=Response[DecideApprovalBatchResponse],
)
async def decide_approval_batch(
    batch_id: UUID,
    body: DecideApprovalBatchRequest,
    request: Request,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    _write_guard: Principal = Depends(require_non_auditor),
    agent_service: AgentService = Depends(get_agent_service),
) -> Response[DecideApprovalBatchResponse]:
    try:
        outcome = await agent_service.decide_approval_batch(
            batch_id=batch_id,
            owner_scope=ctx.scope,
            decisions=[
                BatchDecisionInput(
                    invocation_id=item.invocation_id,
                    expected_subject_digest=item.expected_subject_digest,
                    decision=item.decision,
                    feedback=item.feedback,
                )
                for item in body.decisions
            ],
            principal=ctx.principal,
            actor_ip=get_client_ip(request),
        )
    except ValueError as error:
        raise NotFoundError(str(error)) from error
    return Response.success(
        DecideApprovalBatchResponse(
            run_id=outcome.run_id,
            batch_id=outcome.batch_id,
            results=[
                BatchDecisionResult(
                    invocation_id=result.invocation_id,
                    approval_id=result.approval_id,
                    status=result.status,
                )
                for result in outcome.results
            ],
        )
    )


@service_router.post(
    "/{approval_id}/commands/decide",
    response_model=Response[DecideApprovalResponse],
)
async def service_key_decide_approval(
    approval_id: UUID,
    body: DecideApprovalRequest,
    request: Request,
    key: ServiceKeyContext = Depends(_require_approvals_decide),
    agent_service: AgentService = Depends(get_agent_service),
) -> Response[DecideApprovalResponse]:
    try:
        run_id = await agent_service.decide_approval(
            approval_id=approval_id,
            owner_scope=key.owner_scope,
            decision=body.decision,
            principal=key.approver,
            feedback=body.feedback,
            actor_ip=get_client_ip(request),
            service_key=key.approver_key,
        )
    except ValueError as error:
        raise NotFoundError(str(error)) from error
    return Response.success(
        DecideApprovalResponse(
            run_id=run_id,
            approval_id=approval_id,
            decision=body.decision,
        )
    )
