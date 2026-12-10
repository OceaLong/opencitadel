"""HTTP API composition root and deterministic lifecycle."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from app.application.security.authorization_context import authorization_scope
from app.application.services.runtime_policy_service import RuntimePolicyService
from app.composition.evaluation import (
    build_dataset_service,
    build_environment_service,
    build_recording_service,
    build_suite_service,
)
from app.composition.execution_analysis import build_analysis_factory, build_analysis_preferences
from app.composition.execution_comparison import build_comparison_service
from app.composition.execution_content import (
    build_execution_content_service,
    build_execution_event_service,
    build_execution_view_service,
)
from app.composition.execution_export import build_export_service
from app.composition.resources import (
    DEFAULT_RESOURCE_FACTORIES,
    ResourceFactories,
    open_process_resources,
)
from app.composition.shared import (
    RuntimePolicyRepositoryFactory,
    _default_runtime_policy_repository,
    build_shared_services,
)
from app.composition.tasks import RestartPolicy, TaskFailure, TaskKind, TaskSupervisor
from app.composition.types import ApiRuntime, RuntimeReadiness
from app.domain.models.authorization import AuthorizationContext
from app.infrastructure.adapters.redis_capabilities import (
    RedisRuntimePolicyHintStreamFactory,
)
from app.infrastructure.execution.postgres_mcp_input_requests import PostgresMcpInputRequests
from app.infrastructure.execution.postgres_projection_status import (
    PostgresProjectionStatusQuery,
)
from app.infrastructure.external.runtime_policy_notifier import (
    RuntimePolicyHintListener,
    RuntimePolicyHintPublisher,
)
from app.infrastructure.security.cookie import AuthCookieManager
from app.infrastructure.security.csrf import CsrfService
from app.infrastructure.security.oauth_clients import OAuthClients
from app.runtime_role import ProcessRole
from core.config import DeploymentSettings, load_evidence_signing_settings

logger = logging.getLogger(__name__)


@asynccontextmanager
async def open_api_runtime(
    settings: DeploymentSettings,
    *,
    factories: ResourceFactories = DEFAULT_RESOURCE_FACTORIES,
    runtime_policy_repository_factory: RuntimePolicyRepositoryFactory = (
        _default_runtime_policy_repository
    ),
    on_critical_failure: Callable[[TaskFailure], None] | None = None,
    shutdown_observer=None,
) -> AsyncIterator[ApiRuntime]:
    """Open the complete API graph without constructing kernel workers."""

    readiness = RuntimeReadiness()
    supervisor = TaskSupervisor(
        shutdown_timeout_seconds=settings.shutdown_timeout_seconds,
        on_critical_failure=on_critical_failure,
    )
    async with open_process_resources(
        settings,
        ProcessRole.API,
        factories=factories,
    ) as resources:
        try:
            from app.composition.evidence_signing import build_evidence_signing_keyring
            from app.infrastructure.adapters.anchor_adapters import build_anchor_adapter

            shared = build_shared_services(
                resources,
                supervisor=supervisor,
                runtime_policy_repository_factory=runtime_policy_repository_factory,
                # The evidence signing key ring lives in the API process only.
                evidence_signing_keyring_factory=lambda secrets: build_evidence_signing_keyring(
                    resources.postgres.session_factory,
                    settings,
                    secrets,
                    load_evidence_signing_settings(),
                ),
                # EVIDENCE_ANCHOR=rfc3161 without its optional dependency fails here.
                evidence_anchor_factory=lambda policy: build_anchor_adapter(
                    settings.evidence_anchor,
                    settings.evidence_anchor_url,
                    settings.evidence_anchor_timeout_seconds,
                    outbound_policy=policy,
                ),
            )
            await shared.runtime_policy_reader.initialize()
            from app.composition.physical_budget import verify_physical_policy

            await verify_physical_policy(
                settings=settings, session_factory=resources.postgres.session_factory
            )
            keyring = shared.evidence_signing_keyring
            if keyring is not None and keyring.enabled:
                # Load or create the evidence manifest signing key; replicas
                # starting together serialize on a database lock. Fails closed.
                with authorization_scope(AuthorizationContext.system("api-evidence-signing")):
                    await keyring.ensure_active_key()
            else:
                logger.warning(
                    "evidence packages carry the HMAC signature only: neither SECRETS_KEK nor "
                    "EVIDENCE_SIGNING_PRIVATE_KEY_B64 is configured"
                )

            from app.infrastructure.egress.conf_stores import (
                EgressPolicyPublisherSettings,
                build_egress_policy_publisher,
            )

            runtime_policy_service = RuntimePolicyService(
                repository=shared.runtime_policy_repository,
                audit_service=shared.audit_service,
                hint_publisher=RuntimePolicyHintPublisher(redis=resources.general_redis),
                # API-only: renders the sandbox egress proxy include (P4-A21).
                egress_publisher=build_egress_policy_publisher(EgressPolicyPublisherSettings()),
            )
            # Re-publish the active egress mode so a reseeded, lost or drifted
            # proxy include converges on startup and every ~5 minutes after;
            # failures are logged and audited, never fatal.
            with authorization_scope(AuthorizationContext.system("api-egress-policy")):
                await runtime_policy_service.sync_egress_policy()

            async def _egress_policy_resync() -> None:
                with authorization_scope(AuthorizationContext.system("api-egress-policy")):
                    await runtime_policy_service.run_egress_resync()

            if runtime_policy_service.egress_publishing_enabled:
                await supervisor.start(
                    "egress-policy-resync",
                    _egress_policy_resync,
                    kind=TaskKind.AUXILIARY,
                    restart=RestartPolicy(),
                )
            cookie_manager = AuthCookieManager(
                domain=settings.cookie_domain,
                secure=settings.cookie_secure,
                access_max_age=settings.access_token_ttl_seconds,
                refresh_max_age=settings.refresh_token_ttl_seconds,
            )
            csrf_service = CsrfService()
            oauth_registry = OAuthClients(
                google_client_id=settings.google_client_id,
                google_client_secret=settings.google_client_secret,
                github_client_id=settings.github_client_id,
                github_client_secret=settings.github_client_secret,
            )
            if resources.redis_connectivity.available:
                policy_listener = RuntimePolicyHintListener(
                    streams=RedisRuntimePolicyHintStreamFactory(resources.general_redis),
                    reader=shared.runtime_policy_reader,
                )
                await supervisor.start(
                    "runtime-policy-hints",
                    policy_listener.run,
                    kind=TaskKind.AUXILIARY,
                    restart=RestartPolicy(),
                )
            from app.application.services.kek_rotation_service import KekRotationService
            from app.composition.definition_management import build_definition_management
            from app.composition.effects import build_effect_service
            from app.infrastructure.repositories.db_kek_rotation_lock import (
                PostgresKekRotationLock,
            )

            runtime = ApiRuntime(
                definition_management_factory=lambda authorization: build_definition_management(
                    sessions=resources.postgres.session_factory, authorization=authorization
                ),
                kek_rotation_service=KekRotationService(
                    integration_secrets=shared.integration_secret_service,
                    signing_keys=keyring,
                    lock=PostgresKekRotationLock(resources.postgres.session_factory),
                ),
                input_request_factory=lambda authorization: PostgresMcpInputRequests(
                    session_factory=resources.postgres.session_factory,
                    authorization=authorization,
                ),
                effect_service=build_effect_service(resources=resources, shared=shared),
                settings=settings,
                resources=resources,
                readiness=readiness,
                supervisor=supervisor,
                uow_factory=shared.uow_factory,
                runtime_policy_repository=shared.runtime_policy_repository,
                runtime_policy_reader=shared.runtime_policy_reader,
                runtime_policy_service=runtime_policy_service,
                token_codec=shared.token_codec,
                secret_cipher=shared.secret_cipher,
                password_hasher=shared.password_hasher,
                service_api_key_hasher=shared.service_api_key_hasher,
                cookie_manager=cookie_manager,
                csrf_service=csrf_service,
                oauth_registry=oauth_registry,
                application_urls=shared.application_urls,
                rate_limit_store=shared.rate_limit_store,
                command_ingress=shared.command_ingress,
                run_admission_service=shared.run_admission_service,
                run_control_service=shared.run_control_service,
                run_projection=shared.run_projection,
                sandbox_factory=shared.sandbox_factory,
                object_storage=shared.object_storage,
                file_storage=shared.file_storage,
                session_streams=shared.session_streams,
                notification_streams=shared.notification_streams,
                auth_service=shared.auth_service,
                audit_service=shared.audit_service,
                usage_stats_service=shared.usage_stats_service,
                quota_service=shared.quota_service,
                mcp_integration_service=shared.mcp_integration_service,
                integration_secret_service=shared.integration_secret_service,
                a2a_integration_service=shared.a2a_integration_service,
                inference_model_service=shared.inference_model_service,
                inference_endpoint_service=shared.inference_endpoint_service,
                inference_binding_service=shared.inference_binding_service,
                capability_service=shared.capability_service,
                inference_status_service=shared.inference_status_service,
                skill_service=shared.skill_service,
                team_service=shared.team_service,
                approver_group_service=shared.approver_group_service,
                service_api_key_service=shared.service_api_key_service,
                memory_service=shared.memory_service,
                llm_token_usage_service=shared.llm_token_usage_service,
                status_service=shared.status_service,
                file_service=shared.file_service,
                session_service=shared.session_service,
                resource_binding_service=shared.resource_binding_service,
                agent_service=shared.agent_service,
                knowledge_base_service=shared.knowledge_base_service,
                a2a_server_service=shared.a2a_server_service,
                artifact_service=shared.artifact_service,
                notification_service=shared.notification_service,
                scheduled_job_service=shared.scheduled_job_service,
                evidence_service=shared.evidence_service,
                patrol_pack_service=shared.patrol_pack_service,
                patrol_run_service=shared.patrol_run_service,
                patrol_evidence_service=shared.patrol_evidence_service,
                patrol_remediation_service=shared.patrol_remediation_service,
                compliance_service=shared.compliance_service,
                governance_profile_service=shared.governance_profile_service,
                governance_overview_service=shared.governance_overview_service,
                comparison_factory=lambda scope, principal: build_comparison_service(
                    settings=settings,
                    resources=resources,
                    scope=scope,
                    principal=principal,
                    shared=shared,
                ),
                export_factory=lambda scope, principal: build_export_service(
                    settings=settings,
                    resources=resources,
                    shared=shared,
                    scope=scope,
                    principal=principal,
                ),
                analysis_factory=build_analysis_factory(settings=settings, resources=resources),
                analysis_preferences_factory=lambda: build_analysis_preferences(
                    settings=settings, resources=resources
                ),
                execution_view_factory=lambda authorization: build_execution_view_service(
                    settings=settings, resources=resources, authorization=authorization
                ),
                execution_event_factory=lambda authorization: build_execution_event_service(
                    settings=settings, resources=resources, authorization=authorization
                ),
                environment_factory=lambda authorization: build_environment_service(
                    settings=settings,
                    resources=resources,
                    shared=shared,
                    authorization=authorization,
                ),
                recording_factory=lambda authorization: build_recording_service(
                    settings=settings,
                    resources=resources,
                    shared=shared,
                    authorization=authorization,
                ),
                suite_factory=lambda authorization: build_suite_service(
                    settings=settings,
                    resources=resources,
                    shared=shared,
                    authorization=authorization,
                ),
                dataset_factory=lambda authorization: build_dataset_service(
                    settings=settings,
                    resources=resources,
                    shared=shared,
                    authorization=authorization,
                ),
                execution_content_factory=lambda authorization: build_execution_content_service(
                    settings=settings,
                    resources=resources,
                    uow_factory=shared.uow_factory,
                    artifacts=shared.artifact_service,
                    files=shared.file_service,
                    authorization=authorization,
                ),
                execution_projection_status=PostgresProjectionStatusQuery(
                    session_factory=resources.postgres.session_factory,
                    # None: the per-request identity (admin) drives RLS.
                    authorization=None,
                ),
            )
            readiness.mark_ready()
            yield runtime
        finally:
            readiness.mark_not_ready()
            reports = await supervisor.stop()
            if shutdown_observer is not None:
                shutdown_observer(reports)


__all__ = ["open_api_runtime"]
