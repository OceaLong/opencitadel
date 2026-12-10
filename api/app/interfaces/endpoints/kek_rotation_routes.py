"""Platform-admin KEK rotation: status and re-encryption under the current ``SECRETS_KEK``.

``GET /admin/secrets/kek`` reports rows per kek id (integration secrets and
the stored evidence signing key) and whether a rotation is running anywhere.
``POST /admin/secrets/kek/rotate`` re-encrypts them under the current KEK. It
needs ``confirm_kek_id`` equal to this replica's ``SECRETS_KEK_ID``, runs one
at a time cluster-wide (409 ``KEK_ROTATION_IN_PROGRESS``), is idempotent and
resumable (``max_rows`` bounds one call; call again until ``complete``), and
every attempt is audited (``admin.kek_rotation``) with ids and counts only.
Auditors and other non-admins are refused.
"""

import asyncio

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.application.services.audit_service import AuditService
from app.application.services.kek_rotation_service import (
    KekRotationOutcome,
    KekRotationProgress,
    KekRotationService,
    KekUsage,
)
from app.composition.types import ApiRuntime
from app.domain.errors import AppException, ServerRequestsError
from app.domain.models.audit_log import AuditLog
from app.domain.models.scope import Principal
from app.interfaces.auth_dependencies import require_admin, verify_csrf
from app.interfaces.client_ip import get_client_ip
from app.interfaces.schemas import Response
from app.interfaces.service_dependencies import get_audit_service, require_api_runtime

router = APIRouter(prefix="/admin/secrets/kek", tags=["管理员"])

AUDIT_ACTION = "admin.kek_rotation"


def get_kek_rotation_service(
    runtime: ApiRuntime = Depends(require_api_runtime),
) -> KekRotationService:
    service = runtime.kek_rotation_service
    if service is None:
        raise ServerRequestsError("KEK rotation is not available in this process")
    return service


class KekRotationRequest(BaseModel):
    confirm_kek_id: str = Field(
        min_length=1,
        max_length=32,
        # The kek id format (``core.config.KEK_ID_PATTERN``): lowercase only, so
        # a key pasted here by mistake is refused before it reaches the audit log.
        pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$",
        description="必须等于当前 SECRETS_KEK_ID，防止误操作或副本配置未切换",
    )
    batch_size: int = Field(default=200, ge=1, le=1000)
    max_rows: int | None = Field(
        default=10000,
        ge=1,
        le=1_000_000,
        description="本次最多处理的密文行数；未完成时再次调用继续",
    )


class KekUsageResponse(BaseModel):
    current_kek_id: str
    readable_kek_ids: list[str]
    integration_secrets_by_kek_id: dict[str, int]
    signing_keys_by_kek_id: dict[str, int]
    # Rows (both tables) still under each non-current kek id.
    remaining_by_kek_id: dict[str, int]
    # Kek ids that still hold rows but are not configured on this replica.
    unconfigured_kek_ids: list[str]
    running: bool
    complete: bool

    @classmethod
    def from_usage(cls, usage: KekUsage) -> "KekUsageResponse":
        return cls(
            current_kek_id=usage.current_kek_id,
            readable_kek_ids=list(usage.readable_kek_ids),
            integration_secrets_by_kek_id=dict(usage.integration_secrets),
            signing_keys_by_kek_id=dict(usage.signing_keys),
            remaining_by_kek_id=usage.remaining_by_kek_id,
            unconfigured_kek_ids=list(usage.unconfigured_kek_ids),
            running=usage.running,
            complete=usage.complete,
        )


class KekRotationResponse(BaseModel):
    integration_secrets_rotated: int
    integration_secrets_unreadable: int
    signing_keys_reencrypted: int
    complete: bool
    status: KekUsageResponse

    @classmethod
    def from_outcome(cls, outcome: KekRotationOutcome) -> "KekRotationResponse":
        return cls(
            integration_secrets_rotated=outcome.integration_secrets_rotated,
            integration_secrets_unreadable=outcome.integration_secrets_unreadable,
            signing_keys_reencrypted=outcome.signing_keys_reencrypted,
            complete=outcome.complete,
            status=KekUsageResponse.from_usage(outcome.usage),
        )


@router.get("", response_model=Response[KekUsageResponse])
async def kek_status(
    _admin: Principal = Depends(require_admin),
    service: KekRotationService = Depends(get_kek_rotation_service),
) -> Response[KekUsageResponse]:
    return Response.success(KekUsageResponse.from_usage(await service.usage()))


@router.post(
    "/rotate",
    response_model=Response[KekRotationResponse],
    dependencies=[Depends(verify_csrf)],
)
async def rotate_kek(
    body: KekRotationRequest,
    request: Request,
    principal: Principal = Depends(require_admin),
    service: KekRotationService = Depends(get_kek_rotation_service),
    audit_service: AuditService = Depends(get_audit_service),
) -> Response[KekRotationResponse]:
    log = AuditLog(
        actor_user_id=principal.user_id,
        actor_ip=get_client_ip(request),
        action=AUDIT_ACTION,
        resource_type="secrets_kek",
        resource_id=body.confirm_kek_id,
        request_id=request.headers.get("x-request-id") or "",
    )
    outcome = await audited_rotation(service, audit_service, log, body)
    return Response.success(KekRotationResponse.from_outcome(outcome))


async def audited_rotation(
    service: KekRotationService,
    audit_service: AuditService,
    log: AuditLog,
    body: KekRotationRequest,
) -> KekRotationOutcome:
    """Run one rotation; its audit entry is written however it ends.

    Completed, partial, refused, failed and cancelled (client gone, shutdown)
    runs are all audited, with the counts committed before the run stopped.
    """
    progress = KekRotationProgress()
    metadata: dict = {
        "confirm_kek_id": body.confirm_kek_id,
        "batch_size": body.batch_size,
        "max_rows": body.max_rows,
    }
    try:
        outcome = await service.rotate(
            confirm_kek_id=body.confirm_kek_id,
            batch_size=body.batch_size,
            max_rows=body.max_rows,
            progress=progress,
        )
        metadata.update(outcome="complete" if outcome.complete else "partial")
        return outcome
    except asyncio.CancelledError:
        metadata.update(outcome="cancelled")
        raise
    except BaseException as error:
        data = error.data if isinstance(error, AppException) else None
        code = data.get("code") if isinstance(data, dict) else None
        metadata.update(outcome="refused" if code else "failed", code=code or type(error).__name__)
        raise
    finally:
        metadata.update(
            integration_secrets_rotated=progress.integration_secrets_rotated,
            integration_secrets_unreadable=progress.integration_secrets_unreadable,
            signing_keys_reencrypted=progress.signing_keys_reencrypted,
            remaining_by_kek_id=progress.remaining_by_kek_id,
        )
        # Shielded: a second cancellation cannot drop the entry mid-write.
        await asyncio.shield(audit_service.record(log.model_copy(update={"metadata": metadata})))
