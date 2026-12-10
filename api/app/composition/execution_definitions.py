"""Code-owned baseline; release manifests identify actual source artifacts."""

import hashlib
from pathlib import Path

from app.application.execution import activity_types
from app.application.execution.context_compiler import compile_context
from app.application.execution.decisions import DECISION_PLANNERS
from app.application.execution.decisions.agent_v3 import plan_agent_v3
from app.application.execution.definition_registry import DefinitionRegistry
from app.domain.execution.definition import (
    DefinitionManifest,
    HandlerImplementation,
    SchemaCompatibility,
    WorkerCapabilities,
)
from app.domain.execution.family import RunFamily
from app.domain.execution.run import RunAggregate
from app.domain.runtime_policy.context import ContextPolicy


def build_artifact_digest() -> str:
    root = Path(__file__).resolve().parents[2]
    paths = [*root.joinpath("app").rglob("*.py"), *root.joinpath("core").rglob("*.py")]
    paths.extend(path for path in (root / "pyproject.toml", root / "uv.lock") if path.is_file())
    if not paths:
        raise RuntimeError("execution code artifact is unavailable")
    digest = hashlib.sha256()
    for path in sorted(paths):
        name = path.relative_to(root).as_posix().encode()
        body = path.read_bytes()
        digest.update(len(name).to_bytes(8, "big"))
        digest.update(name)
        digest.update(len(body).to_bytes(8, "big"))
        digest.update(body)
    return digest.hexdigest()


def build_code_definitions() -> DefinitionRegistry:
    aggregate = RunAggregate()

    def schemas(registry):
        return tuple(
            SchemaCompatibility(
                name=name,
                minimum=1,
                maximum=registry.latest_version(name),
                write_version=registry.latest_version(name),
            )
            for name in sorted(registry.registered_names())
        )

    artifact = build_artifact_digest()
    registry = DefinitionRegistry()
    for family, spec in DECISION_PLANNERS.items():
        # v1/v2 Agent planners never delegate; their handler closure stays as released.
        legacy_types = (
            spec.emits_activity_types - {activity_types.CHILD_RUN_START}
            if family == RunFamily.AGENT
            else spec.emits_activity_types
        )
        value = DefinitionManifest(
            family=family,
            definition_version=1,
            planner_version=f"{family.value}.v1",
            compiler_version="context.v1",
            context_protocol_version=1,
            handlers=tuple(
                HandlerImplementation(activity_type=name, handler_version="1")
                for name in sorted(legacy_types)
            ),
            command_schemas=schemas(aggregate.command_registry),
            event_schemas=schemas(aggregate.event_registry),
            build_artifact_digest=artifact,
            context_policy=ContextPolicy(),
        )
        registry.register(value, planner=spec.planner, compiler=compile_context)
        if family in {RunFamily.AGENT, RunFamily.ASK}:
            # Both implementations remain addressable. The planner's exact pin
            # selects legacy round semantics or durable context/final-answer semantics.
            contextual = value.model_copy(
                update={
                    "definition_version": 2,
                    "planner_version": f"{family.value}.v2",
                    "summary_purposes": ("production", "evaluation_subject"),
                    # The release accepts evidence beyond three summary windows;
                    # each of these bounded chunks still gets its own permit.
                    "context_policy": ContextPolicy(compactions_per_round=4),
                    "handlers": tuple(
                        sorted(
                            (
                                *value.handlers,
                                HandlerImplementation(
                                    activity_type=activity_types.CONTEXT_PREPARE,
                                    handler_version="1",
                                ),
                                HandlerImplementation(
                                    activity_type=activity_types.CONTEXT_COMPACT,
                                    handler_version="1",
                                ),
                            ),
                            key=lambda handler: handler.activity_type,
                        )
                    ),
                }
            )
            contextual = DefinitionManifest.model_validate(contextual.model_dump(mode="json"))
            registry.register(contextual, planner=spec.planner, compiler=compile_context)
            # v3: declared round batches (Agent) under the v3 context protocol.
            # v2 Runs keep their exact pin; new admissions take the v3 head.
            batched = contextual.model_copy(
                update={
                    "definition_version": 3,
                    "planner_version": f"{family.value}.v3",
                    "compiler_version": "context.v3",
                    "context_protocol_version": 3,
                    "handlers": tuple(
                        sorted(
                            (
                                *contextual.handlers,
                                HandlerImplementation(
                                    activity_type=activity_types.CHILD_RUN_START,
                                    handler_version="1",
                                ),
                            ),
                            key=lambda handler: handler.activity_type,
                        )
                    )
                    if family == RunFamily.AGENT
                    else contextual.handlers,
                }
            )
            batched = DefinitionManifest.model_validate(batched.model_dump(mode="json"))
            registry.register(
                batched,
                planner=plan_agent_v3 if family == RunFamily.AGENT else spec.planner,
                compiler=compile_context,
            )
            if family == RunFamily.AGENT:
                # v4 (phase 4): the v3 round-batch planner plus the read-only
                # tool.preview dry run before approvals. v1-v3 keep their exact
                # handler closure and never run a preview, but the preview gate
                # still applies to their approvals: cards of preview-capable
                # tools show preview_unavailable, and under require_preview
                # their T2 calls are denied PREVIEW_REQUIRED. New admissions
                # take the v4 head (existing heads are never moved).
                previewed = batched.model_copy(
                    update={
                        "definition_version": 4,
                        "planner_version": f"{family.value}.v4",
                        "handlers": tuple(
                            sorted(
                                (
                                    *batched.handlers,
                                    HandlerImplementation(
                                        activity_type=activity_types.TOOL_PREVIEW,
                                        handler_version="1",
                                    ),
                                ),
                                key=lambda handler: handler.activity_type,
                            )
                        ),
                    }
                )
                previewed = DefinitionManifest.model_validate(previewed.model_dump(mode="json"))
                registry.register(previewed, planner=plan_agent_v3, compiler=compile_context)
                # v5 (phase 4, P4-07): v4 plus the read-only safety.classify
                # Activity. Under a frozen ``safety.injection_detector ==
                # "external"`` the context gate classifies each distinct set of
                # untrusted context text before the model round, and the score
                # can raise that round's tool tiers by one. v1-v4 keep their
                # exact handler closure: they never classify, so ``external``
                # behaves as ``heuristic`` for them. New admissions take the
                # v5 head (existing heads are never moved).
                classified = previewed.model_copy(
                    update={
                        "definition_version": 5,
                        "planner_version": f"{family.value}.v5",
                        "handlers": tuple(
                            sorted(
                                (
                                    *previewed.handlers,
                                    HandlerImplementation(
                                        activity_type=activity_types.SAFETY_CLASSIFY,
                                        handler_version="1",
                                    ),
                                ),
                                key=lambda handler: handler.activity_type,
                            )
                        ),
                    }
                )
                classified = DefinitionManifest.model_validate(classified.model_dump(mode="json"))
                registry.register(classified, planner=plan_agent_v3, compiler=compile_context)
    return registry


def initial_definition_heads(registry):
    """Choose the code release's initial heads; never rewrite an existing head."""
    heads = {}
    for manifest in registry.manifests:
        previous = heads.get(manifest.family)
        if previous is None or manifest.definition_version > previous.definition_version:
            heads[manifest.family] = manifest
    return tuple(heads[family] for family in sorted(heads))


def worker_capabilities(registry: DefinitionRegistry, *, worker_id, boot_id):
    manifests = registry.manifests
    artifacts = {value.build_artifact_digest for value in manifests}
    if len(artifacts) != 1:
        raise ValueError("baseline definitions must bind one actual build artifact")
    return WorkerCapabilities(
        worker_id=worker_id,
        boot_id=boot_id,
        build_artifact_digest=next(iter(artifacts)),
        definitions=tuple(value.pin for value in manifests),
        handlers=tuple(
            sorted(
                {item for value in manifests for item in value.handlers},
                key=lambda item: (item.activity_type, item.handler_version),
            )
        ),
        compilers=tuple(sorted({value.compiler_version for value in manifests})),
        command_schemas=manifests[0].command_schemas,
        event_schemas=manifests[0].event_schemas,
    )
