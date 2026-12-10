"""Evaluation-gate composition: one in-process kernel graph driven by direct polls.

No supervisor, background loop or sandbox pool is started: the gate CLI polls the
kernel lanes, the scheduler and the scoring consumers itself. Object storage is
process-local (``InMemoryObjectStorage``); the replay runtime is wrapped so every
``ReplayMismatch`` and every transport's ``real_sends`` stays observable.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from app.domain.evaluation.errors import ReplayMismatch


@dataclass
class ReplayObservations:
    transports: list = field(default_factory=list)
    mismatches: list[ReplayMismatch] = field(default_factory=list)
    # Native request payloads served by the transports; opt-in diagnostics for tests.
    payloads: list[dict] | None = None

    @property
    def real_sends(self) -> int:
        return sum(transport.real_sends for transport in self.transports)

    def all_mismatches(self) -> list[ReplayMismatch]:
        seen, result = set(), []
        for error in [
            *self.mismatches,
            *(t.mismatch for t in self.transports if t.mismatch is not None),
        ]:
            if id(error) not in seen:
                seen.add(id(error))
                result.append(error)
        return result


class CapturingReplayRuntime:
    """Delegates to the real ReplayRuntime; records mismatches and transports.

    Fail closed: a model call without a cassette transport, or any Activity of a Run
    that is not replaying, raises ``ReplayMismatch("gate_unreplayed_send")`` before
    any provider, tool or memory access. Nothing in the gate process can send.
    """

    _OBSERVED = ("active", "recovery_safe", "tool", "retrieval", "summary", "definitions")

    def __init__(self, runtime, observations: ReplayObservations):
        self._runtime, self.observations = runtime, observations

    def __getattr__(self, name):
        value = getattr(self._runtime, name)
        if name not in self._OBSERVED:
            return value

        async def observed(*args, **kwargs):
            try:
                result = await value(*args, **kwargs)
            except ReplayMismatch as error:
                self.observations.mismatches.append(error)
                raise
            if name == "definitions" and getattr(result, "policy", None) is not None:
                # policy_drift is raised by the catalog's evaluator, inside model.call.
                result = result.model_copy(update={"policy": self._observed(result.policy)})
            if name == "active" and result is not True:
                # Every Run in the gate must replay; a non-replay Run would reach real
                # tools, memory or providers. Fail closed instead.
                self._unreplayed()
            return result

        return observed

    def _observed(self, evaluate):
        async def observed(*args, **kwargs):
            try:
                return await evaluate(*args, **kwargs)
            except ReplayMismatch as error:
                self.observations.mismatches.append(error)
                raise

        return observed

    def _unreplayed(self):
        error = ReplayMismatch("gate_unreplayed_send")
        self.observations.mismatches.append(error)
        raise error

    async def transport(self, context, *, request):
        try:
            transport = await self._runtime.transport(context, request=request)
        except ReplayMismatch as error:
            self.observations.mismatches.append(error)
            raise
        if transport is None:
            # No cassette transport means a real provider send: refused in the gate.
            self._unreplayed()
        if transport is not None:
            self.observations.transports.append(transport)
            if self.observations.payloads is not None:
                original, payloads = transport.replay, self.observations.payloads

                async def replay(payload, *, provider):
                    payloads.append(payload)
                    return await original(payload, provider=provider)

                transport.replay = replay
        return transport


@dataclass
class GateRuntime:
    settings: object
    resources: object
    api_resources: object
    shared: object
    api: object
    suites: object
    kernel: object
    scheduler: object
    rules: object
    storage: object
    observations: ReplayObservations


@asynccontextmanager
async def open_gate_runtime(
    settings, kernel_settings, *, keep_payloads: bool = False
) -> AsyncIterator[GateRuntime]:
    """API-role graph for user commands (seed, import, start); kernel-role graph for lanes."""
    from app.composition.evaluation import (
        build_batch_scheduler,
        build_replay_runtime,
        build_rule_scoring_service,
        build_suite_service,
    )
    from app.composition.evaluation_execution import build_evaluation_execution
    from app.composition.kernel import _build_activity_registry
    from app.composition.kernel_runtime import build_execution_kernel_runtime
    from app.composition.resources import (
        DEFAULT_RESOURCE_FACTORIES,
        ResourceFactories,
        open_process_resources,
    )
    from app.composition.shared import build_shared_services
    from app.composition.tasks import TaskSupervisor
    from app.domain.models.authorization import AuthorizationContext
    from app.infrastructure.storage.memory import InMemoryObjectStorage
    from app.runtime_role import ProcessRole

    storage = InMemoryObjectStorage()
    factories = ResourceFactories(
        postgres=DEFAULT_RESOURCE_FACTORIES.postgres,
        redis=DEFAULT_RESOURCE_FACTORIES.redis,
        storage=lambda _settings: storage,
    )
    async with (
        open_process_resources(settings, ProcessRole.API, factories=factories) as api_resources,
        open_process_resources(
            kernel_settings, ProcessRole.EXECUTION_KERNEL, factories=factories
        ) as resources,
    ):
        api = build_shared_services(
            api_resources,
            supervisor=TaskSupervisor(),
            object_storage_wrapper=lambda _adapter: storage,
        )
        shared = build_shared_services(
            resources,
            supervisor=TaskSupervisor(),
            object_storage_wrapper=lambda _adapter: storage,
        )
        await shared.runtime_policy_reader.initialize()
        from app.composition.physical_budget import initialize_physical_policy

        await initialize_physical_policy(
            settings=kernel_settings, session_factory=resources.postgres.session_factory
        )
        from app.composition.definition_lifecycle import build_definition_publisher
        from app.composition.effects import build_effect_service
        from app.composition.execution_definitions import build_code_definitions
        from app.infrastructure.execution.root_run_resolver import PostgresRootRunResolver

        authorization = AuthorizationContext.system("execution-kernel")
        observations = ReplayObservations(payloads=[] if keep_payloads else None)
        replay = CapturingReplayRuntime(
            build_replay_runtime(settings=kernel_settings, resources=resources, shared=shared),
            observations,
        )
        definitions = build_code_definitions()
        effects = build_effect_service(resources=resources, shared=shared)
        registry = _build_activity_registry(
            shared,
            root_run_resolver=PostgresRootRunResolver(
                session_factory=resources.postgres.session_factory, authorization=authorization
            ),
            definitions=definitions,
            effects=effects,
            replay=replay,
            isolated=None,
        )
        await build_definition_publisher(
            sessions=resources.postgres.session_factory,
            definitions=definitions,
            worker_id="eval-gate",
        ).run_once()
        from app.application.execution.activity_inputs import ActivityObjectStore
        from app.infrastructure.execution.postgres_execution_content import (
            ExecutionContentWriter,
        )

        kernel = build_execution_kernel_runtime(
            settings=kernel_settings,
            session_factory=resources.postgres.session_factory,
            redis=resources.general_redis,
            authorization=authorization,
            activity_registry=registry,
            definitions=definitions,
            worker_id="eval-gate",
            effect_store=effects.store,
            content_writer=ExecutionContentWriter(
                session_factory=resources.postgres.session_factory,
                authorization=authorization,
                objects=ActivityObjectStore(shared.object_storage),
            ),
            evaluation_execution=await build_evaluation_execution(
                settings=kernel_settings, session_factory=resources.postgres.session_factory
            ),
        )
        yield GateRuntime(
            settings=settings,
            resources=resources,
            api_resources=api_resources,
            shared=shared,
            api=api,
            suites=build_suite_service(
                settings=settings,
                resources=api_resources,
                shared=api,
                authorization=AuthorizationContext.system("eval-gate"),
            ),
            kernel=kernel,
            scheduler=build_batch_scheduler(
                settings=kernel_settings, resources=resources, shared=shared
            ),
            rules=build_rule_scoring_service(
                settings=kernel_settings, resources=resources, shared=shared
            ),
            storage=storage,
            observations=observations,
        )


__all__ = ["CapturingReplayRuntime", "GateRuntime", "ReplayObservations", "open_gate_runtime"]
