"""Global-administrator Runtime Policy API and the Cedar policy plane."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.application.services.policy_simulation_service import (
    PolicySimulationService,
    SimulateSubject,
)
from app.application.services.runtime_policy_service import RuntimePolicyService
from app.domain.errors import ForbiddenError
from app.domain.models.scope import Principal, WorkspaceContext
from app.interfaces.auth_dependencies import (
    get_current_principal,
    get_workspace_context,
    require_admin,
)
from app.interfaces.schemas import Response
from app.interfaces.schemas.runtime_policy import (
    ActiveExecutionPolicyResponse,
    ActiveOperationsPolicyResponse,
    CedarPolicyTextRequest,
    CedarValidationResponse,
    CreateExecutionPolicyRevisionRequest,
    CreateOperationsPolicyRevisionRequest,
    CurrentCedarPolicyResponse,
    ExecutionPolicyRevisionListResponse,
    ExecutionPolicyRevisionResponse,
    OperationsPolicyRevisionListResponse,
    OperationsPolicyRevisionResponse,
    PolicyDecisionResponse,
    PublishCedarPolicyRequest,
    RestorePolicyRevisionRequest,
)
from app.interfaces.service_dependencies import get_runtime_policy_service

router = APIRouter()
revisions_router = APIRouter(
    prefix="/runtime-policies",
    tags=["Runtime Policy"],
    dependencies=[Depends(require_admin)],
)
# Reads are open to administrators and auditors; the service audits other readers.
cedar_router = APIRouter(prefix="/admin/runtime-policy/cedar", tags=["Runtime Policy"])


async def _cedar_admin(principal: Principal = Depends(get_current_principal)) -> Principal:
    if not principal.is_admin:
        raise ForbiddenError("需要管理员权限", error_key="errors.adminRequired")
    return principal


def get_policy_simulation_service(
    service: RuntimePolicyService = Depends(get_runtime_policy_service),
) -> PolicySimulationService:
    return PolicySimulationService(runtime_policy=service)


@revisions_router.get("/execution", response_model=Response[ActiveExecutionPolicyResponse])
async def get_active_execution_policy(
    service: RuntimePolicyService = Depends(get_runtime_policy_service),
) -> Response[ActiveExecutionPolicyResponse]:
    active = await service.get_active_execution()
    return Response.success(data=ActiveExecutionPolicyResponse.from_domain(active))


@revisions_router.get(
    "/execution/revisions",
    response_model=Response[ExecutionPolicyRevisionListResponse],
)
async def list_execution_policy_revisions(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    service: RuntimePolicyService = Depends(get_runtime_policy_service),
) -> Response[ExecutionPolicyRevisionListResponse]:
    revisions = await service.list_execution_revisions(limit=limit, offset=offset)
    return Response.success(
        data=ExecutionPolicyRevisionListResponse(
            items=[ExecutionPolicyRevisionResponse.from_domain(item) for item in revisions],
            limit=limit,
            offset=offset,
        )
    )


@revisions_router.post(
    "/execution/revisions",
    response_model=Response[ActiveExecutionPolicyResponse],
)
async def create_execution_policy_revision(
    body: CreateExecutionPolicyRevisionRequest,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    service: RuntimePolicyService = Depends(get_runtime_policy_service),
) -> Response[ActiveExecutionPolicyResponse]:
    active = await service.create_execution(
        policy=body.policy,
        expected_head_version=body.expected_head_version,
        expected_active_revision_id=body.expected_active_revision_id,
        note=body.note,
        actor_user_id=ctx.principal.user_id,
    )
    return Response.success(data=ActiveExecutionPolicyResponse.from_domain(active))


@revisions_router.post(
    "/execution/revisions/{revision_id}/restore",
    response_model=Response[ActiveExecutionPolicyResponse],
)
async def restore_execution_policy_revision(
    revision_id: UUID,
    body: RestorePolicyRevisionRequest,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    service: RuntimePolicyService = Depends(get_runtime_policy_service),
) -> Response[ActiveExecutionPolicyResponse]:
    active = await service.restore_execution(
        revision_id=revision_id,
        expected_head_version=body.expected_head_version,
        expected_active_revision_id=body.expected_active_revision_id,
        note=body.note,
        actor_user_id=ctx.principal.user_id,
    )
    return Response.success(data=ActiveExecutionPolicyResponse.from_domain(active))


@revisions_router.get("/operations", response_model=Response[ActiveOperationsPolicyResponse])
async def get_active_operations_policy(
    service: RuntimePolicyService = Depends(get_runtime_policy_service),
) -> Response[ActiveOperationsPolicyResponse]:
    active = await service.get_active_operations()
    return Response.success(data=ActiveOperationsPolicyResponse.from_domain(active))


@revisions_router.get(
    "/operations/revisions",
    response_model=Response[OperationsPolicyRevisionListResponse],
)
async def list_operations_policy_revisions(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    service: RuntimePolicyService = Depends(get_runtime_policy_service),
) -> Response[OperationsPolicyRevisionListResponse]:
    revisions = await service.list_operations_revisions(limit=limit, offset=offset)
    return Response.success(
        data=OperationsPolicyRevisionListResponse(
            items=[OperationsPolicyRevisionResponse.from_domain(item) for item in revisions],
            limit=limit,
            offset=offset,
        )
    )


@revisions_router.post(
    "/operations/revisions",
    response_model=Response[ActiveOperationsPolicyResponse],
)
async def create_operations_policy_revision(
    body: CreateOperationsPolicyRevisionRequest,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    service: RuntimePolicyService = Depends(get_runtime_policy_service),
) -> Response[ActiveOperationsPolicyResponse]:
    active = await service.create_operations(
        policy=body.policy,
        expected_head_version=body.expected_head_version,
        expected_active_revision_id=body.expected_active_revision_id,
        note=body.note,
        actor_user_id=ctx.principal.user_id,
    )
    return Response.success(data=ActiveOperationsPolicyResponse.from_domain(active))


@revisions_router.post(
    "/operations/revisions/{revision_id}/restore",
    response_model=Response[ActiveOperationsPolicyResponse],
)
async def restore_operations_policy_revision(
    revision_id: UUID,
    body: RestorePolicyRevisionRequest,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    service: RuntimePolicyService = Depends(get_runtime_policy_service),
) -> Response[ActiveOperationsPolicyResponse]:
    active = await service.restore_operations(
        revision_id=revision_id,
        expected_head_version=body.expected_head_version,
        expected_active_revision_id=body.expected_active_revision_id,
        note=body.note,
        actor_user_id=ctx.principal.user_id,
    )
    return Response.success(data=ActiveOperationsPolicyResponse.from_domain(active))


@cedar_router.get("", response_model=Response[CurrentCedarPolicyResponse])
async def get_current_cedar_policy(
    principal: Principal = Depends(get_current_principal),
    service: RuntimePolicyService = Depends(get_runtime_policy_service),
) -> Response[CurrentCedarPolicyResponse]:
    current = await service.get_current_cedar(actor=principal)
    return Response.success(data=CurrentCedarPolicyResponse.from_domain(current))


@cedar_router.post("/validate", response_model=Response[CedarValidationResponse])
async def validate_cedar_policy(
    body: CedarPolicyTextRequest,
    _: Principal = Depends(_cedar_admin),
    service: RuntimePolicyService = Depends(get_runtime_policy_service),
) -> Response[CedarValidationResponse]:
    errors = service.validate_cedar(body.text)
    return Response.success(data=CedarValidationResponse(valid=not errors, errors=list(errors)))


@cedar_router.post("/revisions", response_model=Response[ActiveExecutionPolicyResponse])
async def publish_cedar_policy(
    body: PublishCedarPolicyRequest,
    principal: Principal = Depends(_cedar_admin),
    service: RuntimePolicyService = Depends(get_runtime_policy_service),
) -> Response[ActiveExecutionPolicyResponse]:
    active = await service.publish_cedar(
        text=body.text,
        note=body.note,
        actor_user_id=principal.user_id,
        expected_head_version=body.expected_head_version,
        expected_active_revision_id=body.expected_active_revision_id,
    )
    return Response.success(data=ActiveExecutionPolicyResponse.from_domain(active))


@cedar_router.post("/simulate", response_model=Response[PolicyDecisionResponse])
async def simulate_cedar_policy(
    body: SimulateSubject,
    principal: Principal = Depends(_cedar_admin),
    simulation: PolicySimulationService = Depends(get_policy_simulation_service),
) -> Response[PolicyDecisionResponse]:
    decision = await simulation.simulate(subject=body, actor=principal)
    return Response.success(data=PolicyDecisionResponse.from_domain(decision))


router.include_router(revisions_router)
router.include_router(cedar_router)

__all__ = ["get_policy_simulation_service", "router"]
