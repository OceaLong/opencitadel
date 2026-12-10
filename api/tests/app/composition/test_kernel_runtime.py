from __future__ import annotations

import importlib
import sys

import pytest

from app.execution_kernel import ExecutionKernelRuntime
from app.infrastructure.external.sandbox.factory import SandboxFactory
from app.runtime_role import ProcessRole
from core.config import DeploymentSettings
from tests.app.composition.test_api_runtime import (
    TEST_SETTINGS,
    _PolicyRepository,
    _resource_factories,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(("observe_storage", "activity_concurrency"), [(False, 8), (True, 10)])
async def test_kernel_runtime_contains_execution_services_only(
    monkeypatch, observe_storage, activity_concurrency
) -> None:
    import app.infrastructure.security.cookie as cookie_module
    import app.infrastructure.security.csrf as csrf_module
    import app.infrastructure.security.oauth_clients as oauth_module
    from app.composition.kernel import open_kernel_runtime
    from app.domain.models.authorization import AuthorizationContext

    def reject_api_security(*_args, **_kwargs):
        raise AssertionError("kernel constructed an API presentation security collaborator")

    monkeypatch.setattr(cookie_module, "AuthCookieManager", reject_api_security)
    monkeypatch.setattr(csrf_module, "CsrfService", reject_api_security)
    monkeypatch.setattr(oauth_module, "OAuthClients", reject_api_security)
    # The evidence signing key (and its preset) exists in the API process only:
    # even with a preset in the environment the kernel never loads or decodes it.
    import core.config as config_module

    monkeypatch.setenv("EVIDENCE_SIGNING_PRIVATE_KEY_B64", "AAAA" * 11)
    monkeypatch.setenv("EVIDENCE_SIGNING_KEY_ID", "kernel-must-not-read")

    def reject_signing_key(*_args, **_kwargs):
        raise AssertionError("kernel touched the evidence signing key")

    monkeypatch.setattr(config_module, "load_evidence_signing_settings", reject_signing_key)
    monkeypatch.setattr(config_module, "evidence_signing_private_key", reject_signing_key)
    monkeypatch.setattr(config_module, "EvidenceSigningSettings", reject_signing_key)
    monkeypatch.setattr(
        "app.composition.evidence_signing.build_evidence_signing_keyring", reject_signing_key
    )
    import app.composition.kernel as kernel_module

    built_shared = []
    original_build_shared = kernel_module.build_shared_services

    def record_shared(*args, **kwargs):
        built_shared.append(original_build_shared(*args, **kwargs))
        return built_shared[-1]

    monkeypatch.setattr(kernel_module, "build_shared_services", record_shared)

    async def fake_execution_guard(**kwargs):
        return object()

    monkeypatch.setattr("app.composition.kernel.build_evaluation_execution", fake_execution_guard)
    physical_starts = []

    async def physical_start(**kwargs):
        physical_starts.append(kwargs["settings"])

    monkeypatch.setattr(
        "app.composition.physical_budget.initialize_physical_policy", physical_start
    )
    environment_starts = []

    async def environment_start(**kwargs):
        environment_starts.append(kwargs["settings"])

    monkeypatch.setattr(
        "app.composition.environment_capacity.initialize_environment_capacity", environment_start
    )
    maintenance_actions = []
    capability_starts = []

    async def publish_capabilities(publisher):
        capability_starts.append(publisher)

    async def serve_capabilities(publisher, stop):
        await stop.wait()

    monkeypatch.setattr(
        "app.application.execution.definition_capabilities.DefinitionCapabilityPublisher.run_once",
        publish_capabilities,
    )
    monkeypatch.setattr(
        "app.application.execution.definition_capabilities.DefinitionCapabilityPublisher.serve",
        serve_capabilities,
    )

    async def idle_lane(*args, stop_event, **kwargs):
        if args and callable(args[0]):
            maintenance_actions.append(args[0])
        await stop_event.wait()

    # Composition tests use intentionally nonfunctional storage; exercise loop
    # ownership/shutdown here and actual storage behavior in integration tests.
    monkeypatch.setattr("app.composition.kernel.run_scheduler_loop", idle_lane)
    monkeypatch.setattr("app.composition.kernel.run_maintenance_loop", idle_lane)
    monkeypatch.setattr("app.application.evaluation.runtime.EvaluationRuntime.run", idle_lane)
    from app.infrastructure.execution.postgres_artifact_provenance import (
        ArtifactProvenanceMaintenance,
    )

    maintenance = []

    def capture_maintenance(**kwargs):
        instance = ArtifactProvenanceMaintenance(**kwargs)
        maintenance.append((instance, kwargs["handler"]))
        return instance

    monkeypatch.setattr("app.composition.kernel.ArtifactProvenanceMaintenance", capture_maintenance)
    events: list[str] = []
    observed_storage = []

    def observer(storage):
        observed_storage.append(storage)
        return storage

    settings = TEST_SETTINGS.model_copy(
        update={"execution_activity_max_concurrency": activity_concurrency}
    )
    async with open_kernel_runtime(
        settings,
        factories=_resource_factories(events),
        runtime_policy_repository_factory=lambda _resources: _PolicyRepository(),
        object_storage_wrapper=observer if observe_storage else None,
    ) as runtime:
        assert len(observed_storage) == int(observe_storage)
        assert physical_starts == [settings]
        assert environment_starts == [settings]
        assert isinstance(runtime.execution, ExecutionKernelRuntime)
        assert [shared.evidence_signing_keyring for shared in built_shared] == [None]
        assert len(capability_starts) == 1
        publisher = capability_starts[0]
        assert runtime.execution._activities._definitions is publisher.definitions
        assert (
            runtime.execution.activity_registry.resolve(
                "model.call"
            )._execution_usage.physical_dispatch
            is not None
        )
        assert maintenance[0][1] is runtime.execution
        assert callable(maintenance[0][1].handle)
        assert runtime.execution._activities._content_writer is not None
        # Claims and lease heartbeats use their own pool, sized to the concurrency.
        lease_pool = runtime.execution._activities._store._session_factory.kw["bind"].pool
        assert lease_pool.size() == activity_concurrency + 1
        assert lease_pool._recycle == settings.postgres_pool_recycle_seconds
        assert isinstance(runtime.sandbox_factory, SandboxFactory)
        assert runtime.resources.role is ProcessRole.EXECUTION_KERNEL
        assert runtime.scheduler_service._policy_reader is runtime.policy_reader
        assert runtime.execution.activity_registry.registered_types == (
            "child_run.start",
            "context.compact",
            "context.prepare",
            "knowledge.build",
            "model.call",
            "patrol.execute",
            "patrol.validate",
            "remediation.execute",
            "retrieval.search",
            "safety.classify",
            "tool.call",
            "tool.intent_refresh",
            "tool.preview",
        )
        model_handler = runtime.execution.activity_registry.resolve("model.call")
        compact_handler = runtime.execution.activity_registry.resolve("context.compact")
        prepare_handler = runtime.execution.activity_registry.resolve("context.prepare")
        dispatch = model_handler._execution_usage.physical_dispatch
        assert dispatch.model_validator.sources is compact_handler.sources
        assert dispatch.summary_validator.sources is compact_handler.sources
        assert model_handler._context_validation.sources is compact_handler.sources
        assert prepare_handler.preparation.sources is compact_handler.sources
        assert not hasattr(runtime, "auth_service")
        assert not hasattr(runtime, "oauth_registry")
        assert runtime.readiness.ready is True
        from app.infrastructure.execution.postgres_execution_view import PostgresExecutionView

        cleanup = [
            action
            for action in maintenance_actions
            if getattr(action, "__name__", "") == "cleanup_expired"
        ]
        comparison_lanes = [
            action
            for action in maintenance_actions
            if type(getattr(action, "__self__", None)).__name__ == "ComparisonDiffWorker"
        ]
        assert len(comparison_lanes) == 1
        assert len(cleanup) == 1
        assert isinstance(cleanup[0].__self__, PostgresExecutionView)
        assert cleanup[0].__self__.authorization == AuthorizationContext.system("execution-kernel")
        assert runtime.supervisor.pending_names == (
            "execution-definition-capabilities",
            "evaluation-scheduler",
            "evaluation-reconciler",
            "evaluation-scoring",
            "evaluation-cleanup",
            "scheduler",
            "execution-definitions",
            "execution-export",
            "execution-export-cleanup",
            "comparison-artifact-diff",
            "notification-delivery",
            "patrol-recheck",
            "execution-recovery",
            "execution-effects",
            "artifact-provenance",
            "execution-usage",
            "execution-object-retention",
            "execution-view-cache",
            "sandbox-pool",
            "sandbox-maintenance",
        )

    assert runtime.readiness.ready is False
    assert runtime.supervisor.pending_names == ()
    assert events[-3:] == ["storage:stop", "redis:stop", "postgres:stop"]


@pytest.mark.asyncio
async def test_kernel_rejects_activity_concurrency_above_pool_capacity_before_opening_resources():
    from app.composition.kernel import open_kernel_runtime

    settings = DeploymentSettings(
        _env_file=None,
        env="test",
        postgres_pool_size=1,
        postgres_max_overflow=0,
        execution_activity_max_concurrency=2,
    )
    events = []
    with pytest.raises(ValueError, match=r"execution_activity_max_concurrency.*postgres_pool_size"):
        async with open_kernel_runtime(settings, factories=_resource_factories(events)):
            pytest.fail("invalid worker capacity must fail before the runtime is available")
    assert events == []


def test_kernel_module_cold_import_does_not_load_settings(monkeypatch) -> None:
    import core.config as config

    def fail_if_loaded():
        raise AssertionError("settings loaded during execution kernel import")

    monkeypatch.setattr(config, "load_deployment_settings", fail_if_loaded)
    monkeypatch.setattr(config, "load_deployment_settings", fail_if_loaded)
    sys.modules.pop("app.execution_kernel_main", None)

    module = importlib.import_module("app.execution_kernel_main")

    assert callable(module.main)
    assert callable(module.run_kernel)


def test_evaluation_execution_guard_is_shared_by_command_and_activity_boundaries():
    from app.application.execution.activity_registry import ActivityRegistry
    from app.composition.kernel_runtime import build_execution_kernel_runtime
    from app.domain.models.authorization import AuthorizationContext

    sentinel = object()
    runtime = build_execution_kernel_runtime(
        session_factory=object(),
        redis=object(),
        authorization=AuthorizationContext.system("execution-kernel"),
        activity_registry=ActivityRegistry(),
        evaluation_execution=sentinel,
    )
    assert runtime._activities._execution_gate is sentinel
    assert runtime._command_handler._evaluation_execution is sentinel


def test_inbox_keeps_stable_cancellation_when_no_planner_definition_is_available():
    from app.application.execution.activity_registry import ActivityRegistry
    from app.application.execution.definition_registry import DefinitionRegistry
    from app.composition.kernel_runtime import build_execution_kernel_runtime
    from app.domain.execution.run import RunAggregate
    from app.domain.models.authorization import AuthorizationContext

    runtime = build_execution_kernel_runtime(
        session_factory=object(),
        redis=object(),
        authorization=AuthorizationContext.system("execution-kernel"),
        activity_registry=ActivityRegistry(),
        definitions=DefinitionRegistry(),
    )
    schemas = runtime._inbox._source._supported_schemas
    assert len(schemas) == 1
    assert schemas[0].name == "CancelRun"
    assert schemas[0].minimum == 1
    assert schemas[0].maximum == RunAggregate().command_registry.latest_version("CancelRun")


def test_model_call_handler_receives_the_replay_runtime(monkeypatch):
    from unittest.mock import MagicMock

    import app.composition.kernel as kernel
    from app.application.execution.activities.model_call import ModelCallActivityHandler

    handlers = []
    monkeypatch.setattr(kernel, "create_activity_registry", lambda *items: handlers.extend(items))
    shared = MagicMock()
    shared.context_runtime.handlers.return_value = ()
    replay = object()
    kernel._build_activity_registry(shared, replay=replay)
    [model_call] = [item for item in handlers if isinstance(item, ModelCallActivityHandler)]
    assert model_call._replay_runtime is replay
