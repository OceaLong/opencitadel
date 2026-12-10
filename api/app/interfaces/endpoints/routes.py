from fastapi import APIRouter, Depends

from app.interfaces.auth_dependencies import enforce_auditor_read_only

from . import (
    admin_routes,
    approval_routes,
    approver_group_routes,
    artifact_routes,
    auth_routes,
    capability_routes,
    compliance_routes,
    evaluation_archive_routes,
    evaluation_batch_routes,
    evaluation_configuration_routes,
    evaluation_dataset_routes,
    evaluation_environment_routes,
    evaluation_recording_routes,
    evaluation_review_routes,
    evaluation_summary_routes,
    execution_analysis_routes,
    execution_comparison_routes,
    execution_definition_routes,
    execution_effect_routes,
    execution_export_routes,
    execution_view_routes,
    file_routes,
    inference_routes,
    input_request_routes,
    integration_routes,
    kek_rotation_routes,
    knowledge_base_routes,
    memory_routes,
    metrics_routes,
    observability_admin_routes,
    patrol_routes,
    resource_binding_routes,
    runtime_policy_routes,
    scheduling_routes,
    service_api_key_routes,
    session_routes,
    skill_routes,
    status_routes,
    team_routes,
)


def create_api_routes() -> APIRouter:
    """创建API路由，涵盖整个项目的所有路由管理"""
    # 1.创建APIRouter实例
    api_router = APIRouter()
    authenticated_router = APIRouter(dependencies=[Depends(enforce_auditor_read_only)])

    # 2.公开模块：认证引导、健康检查、公开分享等
    api_router.include_router(auth_routes.router)
    api_router.include_router(status_routes.health_router)
    api_router.include_router(status_routes.router)
    api_router.include_router(metrics_routes.router)
    api_router.include_router(team_routes.public_invitation_router)

    # 3.默认鉴权模块：新增业务接口若无明确公开需求，应放在这里。
    authenticated_router.include_router(admin_routes.router)
    authenticated_router.include_router(observability_admin_routes.router)
    authenticated_router.include_router(kek_rotation_routes.router)
    authenticated_router.include_router(team_routes.router)
    authenticated_router.include_router(team_routes.invitation_router)
    authenticated_router.include_router(approver_group_routes.router)
    authenticated_router.include_router(service_api_key_routes.router)
    authenticated_router.include_router(file_routes.router)
    authenticated_router.include_router(execution_view_routes.router)
    authenticated_router.include_router(execution_effect_routes.router)
    authenticated_router.include_router(input_request_routes.router)
    authenticated_router.include_router(execution_definition_routes.router)
    authenticated_router.include_router(execution_comparison_routes.router)
    authenticated_router.include_router(execution_analysis_routes.router)
    authenticated_router.include_router(execution_export_routes.router)
    authenticated_router.include_router(evaluation_dataset_routes.router)
    authenticated_router.include_router(evaluation_recording_routes.router)
    authenticated_router.include_router(evaluation_environment_routes.router)
    authenticated_router.include_router(evaluation_archive_routes.router)
    authenticated_router.include_router(evaluation_batch_routes.router)
    authenticated_router.include_router(evaluation_summary_routes.router)
    authenticated_router.include_router(evaluation_review_routes.router)
    authenticated_router.include_router(evaluation_configuration_routes.router)
    authenticated_router.include_router(session_routes.router)
    authenticated_router.include_router(approval_routes.router)
    authenticated_router.include_router(approval_routes.inbox_router)
    authenticated_router.include_router(resource_binding_routes.router)
    authenticated_router.include_router(runtime_policy_routes.router)
    authenticated_router.include_router(integration_routes.router)
    authenticated_router.include_router(inference_routes.router)
    authenticated_router.include_router(capability_routes.router)
    authenticated_router.include_router(skill_routes.router)
    authenticated_router.include_router(memory_routes.memory_router)
    authenticated_router.include_router(knowledge_base_routes.router)
    authenticated_router.include_router(artifact_routes.router)
    authenticated_router.include_router(scheduling_routes.scheduled_router)
    authenticated_router.include_router(scheduling_routes.notification_router)
    authenticated_router.include_router(compliance_routes.router)
    authenticated_router.include_router(compliance_routes.signing_keys_router)
    authenticated_router.include_router(patrol_routes.router)
    api_router.include_router(scheduling_routes.webhook_router)
    # Service-key routes authenticate X-Api-Key themselves (scope-gated).
    api_router.include_router(approval_routes.service_router)
    api_router.include_router(artifact_routes.share_router)
    api_router.include_router(authenticated_router)

    # 4.返回api路由实例
    return api_router


router = create_api_routes()
