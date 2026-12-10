"""Single application boundary for creating every execution Run family."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import wraps
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.command_ingress import CommandIngress, CommandSink
from app.application.execution.context_collection import ContextInputCollectionStore
from app.application.execution.context_safety import warn_external_detector_not_classified
from app.application.execution.decisions.context import context_enabled
from app.application.execution.run_grants import DEFAULT_GRANT_TTL, issue_run_grant
from app.application.ports.run_principals import RunPrincipalStoreFactory
from app.application.services.runtime_policy_reader import PolicyHeadReader
from app.domain.execution.commands import CommandContext, JsonValue, RegisteredCommand
from app.domain.execution.definition import DefinitionManifest, DefinitionPin
from app.domain.execution.errors import AdmissionLimitExceededError
from app.domain.execution.run import RunFamily
from app.domain.models.scope import OwnerScope
from app.domain.repositories.uow import IUnitOfWork
from app.domain.runtime_policy import ExecutionPolicy
from app.domain.runtime_policy.revision import ExecutionPolicyRevision
from app.domain.runtime_policy.snapshot import RunPolicySnapshot, derive_run_policy_snapshot


def run_id_for_idempotency_key(idempotency_key: str) -> UUID:
    """Return the stable formal Run identity reserved by an admission key."""

    return uuid5(NAMESPACE_URL, f"opencitadel:run:{idempotency_key}")


def _in_admission_transaction(method):
    @wraps(method)
    async def invoke(self, **kwargs):
        sink = kwargs.get("command_sink")
        transaction = getattr(sink, "admission_transaction", None)
        if transaction is not None:
            async with transaction() as (bound_sink, work):
                return await method(
                    self, **{**kwargs, "command_sink": bound_sink, "inference_read_context": work}
                )
        if sink is None and self._transaction_factory is not None:
            async with self._transaction_factory() as work:
                result = await method(
                    self,
                    **{
                        **kwargs,
                        "command_sink": work.execution_commands,
                        "inference_read_context": work,
                    },
                )
                await work.commit()
                return result
        return await method(self, **kwargs)

    return invoke


class RunAdmissionService:
    def __init__(
        self,
        *,
        command_ingress: CommandIngress,
        activity_objects: ActivityObjectStore,
        policy_heads: PolicyHeadReader,
        max_active_runs_per_scope: int = 0,
        clock=None,
        configuration_resolver: Callable | None = None,
        definition_resolver: Callable | None = None,
        context_resource_resolver: Callable | None = None,
        transaction_factory: Callable | None = None,
        run_principals: RunPrincipalStoreFactory | None = None,
        grant_ttl: timedelta = DEFAULT_GRANT_TTL,
        definition_lookup: Callable[..., Awaitable[DefinitionManifest]] | None = None,
        execution_revisions: Callable[[UUID], Awaitable[ExecutionPolicyRevision]] | None = None,
    ) -> None:
        if max_active_runs_per_scope < 0:
            raise ValueError("max_active_runs_per_scope must not be negative")
        self._configuration_resolver = configuration_resolver
        self._definition_resolver = definition_resolver
        # Explicit-pin admissions (delegated child Runs, P3-07): the manifest of
        # a pin the caller already holds, receipted in the admission transaction.
        self._definition_lookup = definition_lookup
        # Inherited-snapshot admissions (delegated child Runs, spec §5): the
        # parent's exact Execution Policy revision, loaded by id.
        self._execution_revisions = execution_revisions
        self._context_resource_resolver = context_resource_resolver
        self._transaction_factory = transaction_factory
        self._commands = command_ingress
        self._objects = activity_objects
        self._policy_heads = policy_heads
        self._max_active_runs_per_scope = max_active_runs_per_scope
        self._clock = clock or (lambda: datetime.now(UTC))
        # Issues each Run's principal and delegated grant in the admission
        # transaction (P4-05); absent only in narrow unit harnesses.
        self._run_principals = run_principals
        self._grant_ttl = grant_ttl

    @_in_admission_transaction
    async def admit(
        self,
        *,
        family: RunFamily,
        source_entity_type: str,
        source_entity_id: str,
        owner_scope: OwnerScope,
        private_input: dict[str, JsonValue] | None,
        public_input: dict[str, JsonValue],
        private_input_factory: (
            Callable[[ExecutionPolicy], Awaitable[dict[str, JsonValue]]] | None
        ) = None,
        workflow: dict[str, JsonValue] | None = None,
        idempotency_key: str | None = None,
        run_id: UUID | None = None,
        parent_run_id: UUID | None = None,
        correlation_id: UUID | None = None,
        command_sink: CommandSink | None = None,
        usage_purpose: str = "production",
        configuration_resolver: Callable | None = None,
        inference_read_context: IUnitOfWork | None = None,
        input_adapter: Callable | None = None,
        judge_admission=None,
        delegated: bool = False,
        definition_pin: DefinitionPin | None = None,
        parent_policy_snapshot: RunPolicySnapshot | None = None,
        admission_guard: Callable[[IUnitOfWork], Awaitable[None]] | None = None,
    ) -> UUID:
        resolved_run_id = run_id or (
            run_id_for_idempotency_key(idempotency_key) if idempotency_key else uuid4()
        )
        command_id = (
            uuid5(NAMESPACE_URL, f"opencitadel:admit:{idempotency_key}")
            if idempotency_key
            else uuid4()
        )
        now = self._clock()
        pin = manifest = None
        if definition_pin is not None:
            # A child Run runs its parent's exact definition, never the head.
            if self._definition_lookup is None:
                raise ValueError("explicit definition pin requires a definition lookup")
            if definition_pin.family != family:
                raise ValueError("admission definition family mismatch")
            pin = definition_pin
            manifest = await self._definition_lookup(
                definition_pin,
                scope=owner_scope,
                command_id=command_id,
                run_id=resolved_run_id,
                read_context=inference_read_context,
                command_sink=command_sink,
            )
            manifest.require_pin(pin)
        elif self._definition_resolver is not None:
            pin, manifest = await self._definition_resolver(
                family=family,
                scope=owner_scope,
                command_id=command_id,
                run_id=resolved_run_id,
                read_context=inference_read_context,
                command_sink=command_sink,
            )
            manifest.require_pin(pin)
            if pin.family != family:
                raise ValueError("admission definition family mismatch")
        if parent_policy_snapshot is not None:
            # A delegated child runs under its parent's frozen policy, never a
            # head published after the parent was admitted.
            if self._execution_revisions is None:
                raise ValueError("inherited policy snapshot requires an execution revision lookup")
            if parent_policy_snapshot.family != family:
                raise ValueError("inherited policy snapshot family mismatch")
            policy_revision = await self._execution_revisions(
                parent_policy_snapshot.execution_revision_id
            )
            if (
                policy_revision.id != parent_policy_snapshot.execution_revision_id
                or policy_revision.digest != parent_policy_snapshot.execution_policy_digest
            ):
                raise ValueError("inherited policy snapshot does not match its revision")
            policy_snapshot = parent_policy_snapshot
        else:
            active_policy = await self._policy_heads.active_execution(
                require_fresh=True,
                now=now,
            )
            policy_revision = active_policy.revision
            policy_snapshot = derive_run_policy_snapshot(active_policy, family)
            warn_external_detector_not_classified(
                policy_snapshot.common.safety, policy_revision.id, pin, manifest
            )
        if (private_input is None) == (private_input_factory is None):
            raise ValueError("provide exactly one private Run input source")
        resolved_private_input = (
            await private_input_factory(policy_revision.policy)
            if private_input_factory is not None
            else private_input
        )
        if resolved_private_input is None:
            raise RuntimeError("private Run input resolution failed")
        resolved_private_input = dict(resolved_private_input)
        resolved_private_input.pop("_context_skill", None)
        resolved_private_input.pop("_context_skill_catalog", None)
        resolved_private_input.pop("_context_files", None)
        if not delegated:
            # Only a delegated child admission may carry the trusted delegation
            # block (it narrows the child's tools); never from other callers.
            resolved_private_input.pop("_delegation", None)
        if input_adapter is not None:
            # The adapter sees the actual request-pinned definition, after its
            # same-transaction receipt is fixed and before configuration capture.
            resolved_private_input = dict(await input_adapter(resolved_private_input, manifest))
        if "skill_bindings" in resolved_private_input and not _loads_skills(pin, manifest):
            # P3-11: only pins whose planner carries loaded skills (Agent v3/v4,
            # prepared context) list loadable skills; others keep the primary only.
            resolved_private_input.pop("skill_bindings")
        if context_enabled(manifest) and self._context_resource_resolver is not None:
            resolved_private_input = await self._context_resource_resolver(
                work=inference_read_context,
                scope=owner_scope,
                payload=resolved_private_input,
                run_id=resolved_run_id,
            )
        elif context_enabled(manifest) and (
            resolved_private_input.get("skill_id")
            or resolved_private_input.get("skill_bindings")
            or resolved_private_input.get("attachments")
        ):
            raise ValueError("CONTEXT_RESOURCE_DEPENDENCIES_UNAVAILABLE")
        resolved_private_input.pop("_context_collection", None)
        if context_enabled(manifest) and resolved_private_input.get("conversation"):
            if source_entity_type == "session":
                raise ValueError("CONTEXT_SESSION_REQUIRES_FORMAL_CUT")
            collection = await ContextInputCollectionStore(self._objects).freeze(
                resolved_run_id,
                owner_scope,
                resolved_private_input["conversation"],
                manifest.context_policy,
            )
            resolved_private_input.update(
                conversation=[], _context_collection=collection.model_dump(mode="json")
            )
        resolved_private_input.pop("_execution_definition", None)
        if pin is not None:
            resolved_private_input["_execution_definition"] = pin.model_dump(mode="json")
        if usage_purpose == "business":
            usage_purpose = "production"
        if usage_purpose not in {"production", "evaluation_subject", "evaluation_judge", "unknown"}:
            raise ValueError("invalid admitted usage purpose")
        # Trusted server call parameter, never a marker copied from private input.
        marker = {"purpose": usage_purpose}
        if configuration_resolver is not None:
            marker["configuration_id"] = await configuration_resolver(
                owner_scope,
                resolved_run_id,
                policy_revision.policy,
                **(
                    {"inference_read_context": inference_read_context}
                    if inference_read_context is not None
                    else {}
                ),
            )
        elif self._configuration_resolver is not None:
            configuration_id = await self._configuration_resolver(
                owner_scope,
                resolved_run_id,
                policy_revision.id,
                resolved_private_input,
                usage_purpose,
                **(
                    {"inference_read_context": inference_read_context}
                    if inference_read_context is not None
                    else {}
                ),
                **({"execution_policy": policy_revision.policy} if pin is not None else {}),
                # Trusted parameter: a delegated child inherits its parent's requester.
                **(
                    {"delegated_parent_run_id": parent_run_id}
                    if delegated and parent_run_id is not None
                    else {}
                ),
            )
            if configuration_id is not None:
                marker["configuration_id"] = configuration_id
        workflow = dict(workflow or {})
        workflow.pop("judge_protocol", None)
        workflow.pop("judge_intent", None)
        if judge_admission is not None:
            from app.domain.evaluation.judge_protocol import JudgeAdmission

            if (
                type(judge_admission) is not JudgeAdmission
                or judge_admission.run_id != resolved_run_id
                or family != RunFamily.ASK
                or usage_purpose != "evaluation_judge"
                or source_entity_type != "evaluation_judge"
                or source_entity_id != str(judge_admission.intent_id)
            ):
                raise ValueError("judge_admission_invalid")
            workflow.update(judge_protocol=1, judge_intent=str(judge_admission.intent_id))
        elif usage_purpose == "evaluation_judge":
            raise ValueError("judge_admission_required")
        resolved_private_input = {**resolved_private_input, "_execution_usage": marker}
        input_ref, input_digest = await self._objects.put_input(
            resolved_run_id,
            resolved_private_input,
            scope=owner_scope,
        )
        guard = getattr(self._objects, "guard_publication", None)
        if guard is not None:
            await guard(resolved_run_id, owner_scope, inference_read_context)
            if parent_run_id is not None:
                await guard(parent_run_id, owner_scope, inference_read_context)
        if self._run_principals is not None:
            if inference_read_context is None:
                raise RuntimeError("run principal issuance requires the admission transaction")
            # Same transaction as CreateRun: a failed admission leaves neither row.
            await issue_run_grant(
                self._run_principals(inference_read_context),
                work=inference_read_context,
                run_id=resolved_run_id,
                family=family,
                owner_scope=owner_scope,
                purpose=usage_purpose,
                pin=pin,
                private_input=resolved_private_input,
                workflow=workflow,
                policy_snapshot=policy_snapshot,
                parent_run_id=parent_run_id,
                delegated=delegated,
                now=now,
                ttl=self._grant_ttl,
            )
        if admission_guard is not None:
            if inference_read_context is None:
                raise RuntimeError("an admission guard requires the admission transaction")
            # Caller re-checks (e.g. the delegate gate) in the transaction
            # that writes CreateRun; its locks are held until that commit.
            await admission_guard(inference_read_context)
        owner_user_id = None if owner_scope.team_id else owner_scope.user_id
        await self._commands.submit(
            RegisteredCommand(
                command_id=command_id,
                command_type="CreateRun",
                # Greenfield v1 baseline (EVOLUTION.md): the registry rejects
                # any submission that is not the latest registered version.
                command_schema_version=3,
                run_id=resolved_run_id,
                expected_stream_version=0,
                payload={
                    "family": family.value,
                    "definition_pin": pin.model_dump(mode="json") if pin is not None else None,
                    "definition_manifest": manifest.model_dump(mode="json")
                    if manifest is not None
                    else None,
                    "source_entity_type": source_entity_type,
                    "source_entity_id": source_entity_id,
                    "parent_run_id": (str(parent_run_id) if parent_run_id is not None else None),
                    "semantic_payload": {
                        "input_ref": input_ref,
                        "input_digest": input_digest,
                        **(workflow or {}),
                    },
                    "public_input": public_input,
                    "policy_snapshot": policy_snapshot.model_dump(mode="json"),
                },
            ),
            CommandContext(
                owner_user_id=owner_user_id,
                team_id=owner_scope.team_id,
                correlation_id=correlation_id or resolved_run_id,
                causation_id=None,
                issued_at=now,
            ),
            sink=command_sink,
            **(
                {"max_active_runs": self._max_active_runs_per_scope}
                if self._max_active_runs_per_scope > 0
                else {}
            ),
        )
        return resolved_run_id


def _loads_skills(pin: DefinitionPin | None, manifest: DefinitionManifest | None) -> bool:
    """Whether the pinned planner turns ``skill_load`` into loaded skills (P3-11)."""
    from app.application.execution.tool_exposure import EXPOSURE_RECORDING_PLANNERS

    return (
        pin is not None
        and pin.family == RunFamily.AGENT
        and pin.planner_version in EXPOSURE_RECORDING_PLANNERS
        and context_enabled(manifest)
    )


__all__ = [
    "AdmissionLimitExceededError",
    "RunAdmissionService",
    "run_id_for_idempotency_key",
]
