import hashlib
import logging
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request
from starlette.responses import Response, StreamingResponse

from app.application.services.audit_service import AuditService
from app.application.services.compliance_service import ComplianceService
from app.application.services.evidence_service import (
    EvidenceService,
    EvidenceSessionNotFoundError,
)
from app.application.services.governance_overview_service import GovernanceOverviewService
from app.application.services.governance_profile_service import GovernanceProfileService
from app.domain.errors import AppException, NotFoundError
from app.domain.models.audit_log import AuditLog
from app.domain.models.scope import Principal
from app.interfaces.auth_dependencies import get_current_principal, require_auditor_or_admin
from app.interfaces.client_ip import get_client_ip
from app.interfaces.schemas import Response as ApiResponse
from app.interfaces.schemas.compliance import (
    ChainVerifyResponse,
    ComplianceReportResponse,
    EvidenceSessionItem,
    EvidenceSessionListResponse,
    GovernanceOverviewResponse,
    SigningKeyItem,
    SigningKeysResponse,
)
from app.interfaces.service_dependencies import (
    get_audit_service,
    get_compliance_service,
    get_evidence_service,
    get_governance_overview_service,
    get_governance_profile_service,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["合规证据"])
# Published evidence-verification material: any authenticated principal.
signing_keys_router = APIRouter(prefix="/compliance", tags=["合规证据"])
# Always revalidate (a rotation must be visible at once); the ETag makes it cheap.
_SIGNING_KEYS_CACHE_CONTROL = "no-cache"


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 9110 weak comparison over an If-None-Match list (``*`` matches)."""
    if not if_none_match:
        return False
    for candidate in if_none_match.split(","):
        candidate = candidate.strip()
        if candidate == "*":
            return True
        candidate = candidate.removeprefix("W/")
        if candidate == etag:
            return True
    return False


@signing_keys_router.get(
    "/signing-keys",
    response_model=ApiResponse[SigningKeysResponse],
    dependencies=[Depends(get_current_principal)],
)
async def list_signing_keys(
    request: Request,
    response: Response,
    service: EvidenceService = Depends(get_evidence_service),
):
    """Evidence manifest signing public keys (active and retired), never private keys."""
    keys = await service.signing_public_keys()
    body = SigningKeysResponse(keys=[SigningKeyItem(**key) for key in keys])
    etag = '"' + hashlib.sha256(body.model_dump_json().encode()).hexdigest() + '"'
    headers = {"Cache-Control": _SIGNING_KEYS_CACHE_CONTROL, "ETag": etag}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return ApiResponse.success(data=body)


@router.get(
    "/audit/verify-chain",
    response_model=ApiResponse[ChainVerifyResponse],
    dependencies=[Depends(require_auditor_or_admin)],
)
async def verify_chain(
    audit_service: AuditService = Depends(get_audit_service),
):
    result = await audit_service.verify_chain()
    return ApiResponse.success(data=ChainVerifyResponse(**result))


@router.get(
    "/audit/verify-chain/sessions/{session_id}",
    response_model=ApiResponse[ChainVerifyResponse],
    dependencies=[Depends(require_auditor_or_admin)],
)
async def verify_session_chain(
    session_id: str,
    audit_service: AuditService = Depends(get_audit_service),
):
    result = await audit_service.verify_session_chain(session_id)
    return ApiResponse.success(data=ChainVerifyResponse(**result))


@router.get(
    "/evidence/sessions",
    response_model=ApiResponse[EvidenceSessionListResponse],
    dependencies=[Depends(require_auditor_or_admin)],
)
async def list_evidence_sessions(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    service: EvidenceService = Depends(get_evidence_service),
):
    items = await service.list_evidence_sessions(limit=limit, offset=offset)
    return ApiResponse.success(
        data=EvidenceSessionListResponse(sessions=[EvidenceSessionItem(**item) for item in items])
    )


async def _record_attempt(audit_service: AuditService, log: AuditLog) -> None:
    """Audit a failed export attempt; never masks the original error."""
    try:
        await audit_service.record(log)
    except Exception:  # the export failure is what the caller sees
        logger.warning("evidence export attempt could not be audited", exc_info=True)


@router.get("/evidence/sessions/{session_id}/package")
async def download_evidence_package(
    session_id: str,
    request: Request,
    include_content: bool = Query(
        False,
        description="附带脱敏后的 prompt/响应/工具 IO 原文（受 EVIDENCE_MAX_CONTENT_BYTES 限制）",
    ),
    anchor: bool = Query(False, description="请求对 manifest 做时间戳锚定"),
    principal: Principal = Depends(require_auditor_or_admin),
    service: EvidenceService = Depends(get_evidence_service),
    audit_service: AuditService = Depends(get_audit_service),
):
    def _audit(outcome: str, **details) -> AuditLog:
        return AuditLog(
            actor_user_id=principal.user_id,
            actor_ip=get_client_ip(request),
            action="evidence.package.export",
            resource_type="session",
            resource_id=session_id,
            session_id=session_id,
            request_id=request.headers.get("x-request-id") or "",
            metadata={
                "outcome": outcome,
                "include_content": include_content,
                "anchor": anchor,
                **details,
            },
        )

    try:
        data, summary = await service.build_session_evidence_package_with_summary(
            session_id, include_content=include_content, anchor=anchor
        )
    except EvidenceSessionNotFoundError as exc:
        await _record_attempt(audit_service, _audit("not_found"))
        raise NotFoundError(
            "会话不存在", error_key="apiErrors.compliance.evidencePackageNotFound"
        ) from exc
    except Exception:
        await _record_attempt(audit_service, _audit("failed"))
        raise
    # Recorded before any byte is returned: an export that cannot be audited
    # (content or not) is not served.
    await audit_service.record(_audit("exported", **summary))
    return StreamingResponse(
        iter([data]),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="evidence-{session_id}.zip"'},
    )


@router.get(
    "/compliance/report",
    dependencies=[Depends(require_auditor_or_admin)],
)
async def get_compliance_report(
    framework: str | None = Query(None),
    start: datetime | None = Query(None),
    end: datetime | None = Query(None),
    format: str = Query("json", pattern="^(json|md|pdf)$"),
    service: ComplianceService = Depends(get_compliance_service),
):
    frameworks: list[str] | None = [framework] if framework else None
    report = await service.build_report(start_at=start, end_at=end, frameworks=frameworks)
    if format == "json":
        return ApiResponse.success(data=ComplianceReportResponse(report=report))
    if format == "md":
        return Response(
            content=service.render_markdown(report),
            media_type="text/markdown; charset=utf-8",
        )
    pdf = service.render_pdf(report)
    if pdf is None:
        raise AppException(
            code=501,
            status_code=501,
            msg="PDF rendering is unavailable; use the json or md format instead",
            error_key="apiErrors.compliance.pdfUnavailable",
        )
    return Response(content=pdf, media_type="application/pdf")


@router.get(
    "/governance/sessions/{session_id}/profile",
    dependencies=[Depends(require_auditor_or_admin)],
)
async def get_governance_profile(
    session_id: str,
    service: GovernanceProfileService = Depends(get_governance_profile_service),
):
    # Auditors and admins may inspect any session's governance evidence. This
    # endpoint is gated by require_auditor_or_admin, so cross-owner reads are
    # intentional here -- mirrors download_evidence_package, which likewise
    # passes scope=None. Using the caller's personal ctx.scope previously made
    # every cross-owner session return 404 (even for admins).
    profile = await service.build_profile(session_id, scope=None)
    return ApiResponse.success(data=profile)


@router.get(
    "/governance/overview",
    response_model=ApiResponse[GovernanceOverviewResponse],
    dependencies=[Depends(require_auditor_or_admin)],
)
async def get_governance_overview(
    days: int = Query(30, ge=1, le=365),
    service: GovernanceOverviewService = Depends(get_governance_overview_service),
):
    overview = await service.build_overview(days=days)
    return ApiResponse.success(data=GovernanceOverviewResponse(**overview))
