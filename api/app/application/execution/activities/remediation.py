"""Durable governed remediation Activity.

Before any actuator contact the Activity re-evaluates the remediation with the
policy evaluation entry (second evaluation) and compares it with the verdict
the remediation Run was admitted with: a kill switch hit is ``KILL_SWITCH``, an
unavailable policy ``POLICY_UNAVAILABLE``, a different tier/revision/input
digest ``POLICY_DRIFT`` and a T3 is denied -- none of them sends. An approved
Actuator plan is then recomputed: a changed one is ``TOOL_PREVIEW_CHANGED``,
carrying the recomputed plan card the step's re-approval binds (decision ⑪).

These deny checks (and the remediation.mode gate) guard the first send only.
Once the operation was sent (its effect journal left ``prepared``, or the
proposal was claimed for execution), a re-run Activity goes straight to
recovery so an applied change is always recorded.
"""

import logging
from hashlib import sha256
from typing import Protocol
from uuid import UUID

from pydantic import ValidationError

from app.application.execution import activity_types
from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.decisions.patrol import POLICY_UNAVAILABLE_MARKER
from app.application.execution.policy_evaluation import (
    KILL_SWITCH,
    PolicyEvaluationService,
    policy_drifted,
)
from app.application.services.patrol_remediation_service import (
    CREDENTIAL_LEAK_BLOCKED,
    TOOL_PREVIEW_CHANGED,
    RemediationPlanChanged,
    actuator_argument_leaks,
)
from app.application.services.runtime_policy_reader import OperationsPolicyReader
from app.domain.errors import NotFoundError
from app.domain.execution.activity import (
    ActivityContext,
    ActivityOutcome,
    ActivityRequest,
)
from app.domain.execution.effect import EffectOperationSpec
from app.domain.execution.preview import PREVIEW_CHANGE_LIMIT
from app.domain.execution.serialization import canonical_json_bytes
from app.domain.models.patrol import PatrolRemediationStatus
from app.domain.models.scope import OwnerScope
from app.domain.runtime_policy import ActivityExecutionPolicy, PatrolRemediationMode
from app.domain.services.policy.model import POLICY_UNAVAILABLE, PolicyDecision
from app.domain.utils.time_utils import utc_now

logger = logging.getLogger(__name__)

# The proposal was claimed for its one send (execute() moves PROPOSED ->
# EXECUTING before contacting the actuator).
_SEND_CLAIMED = frozenset(
    {
        PatrolRemediationStatus.EXECUTING,
        PatrolRemediationStatus.UNKNOWN,
        PatrolRemediationStatus.EXECUTED,
        PatrolRemediationStatus.VERIFIED,
    }
)


def _not_sent(reason: str) -> ActivityOutcome:
    return ActivityOutcome(
        status="failed",
        failure_code="POLICY_DENIED",
        public_data={"status": "not_sent", "reason": reason},
    )


def _patrol_execution_run(payload: dict) -> UUID | None:
    raw = payload.get("patrol_execution_run_id")
    try:
        return UUID(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


class RemediationExecutor(Protocol):
    async def get(self, remediation_id: str, scope: OwnerScope): ...

    async def execute(
        self,
        remediation_id: str,
        session_id: str,
        idempotency_key: str,
        scope: OwnerScope,
        *,
        policy: ActivityExecutionPolicy,
    ) -> dict: ...

    async def verify_plan(
        self,
        remediation_id: str,
        scope: OwnerScope,
        approved: dict,
        *,
        policy: ActivityExecutionPolicy,
        reapprovable: bool = True,
    ) -> None: ...


class RemediationActivityHandler:
    activity_type = activity_types.REMEDIATION_EXECUTE
    # A remediation performs external side effects (actuator writes). After a
    # crash the outcome of an already-started call is unknowable, so recovery
    # must NOT blindly replay it: the worker settles the activity as
    # outcome-unknown instead (K2-8 幂等复核).
    idempotent = False

    def __init__(
        self,
        *,
        objects: ActivityObjectStore,
        executor: RemediationExecutor,
        policy_reader: OperationsPolicyReader,
        isolated=None,
        effects=None,
        policy_evaluation: PolicyEvaluationService | None = None,
    ) -> None:
        # ``None``: a policy-evaluated remediation is denied POLICY_UNAVAILABLE.
        self._policy_evaluation = policy_evaluation
        self._effects = effects
        self._isolated = isolated
        self._objects = objects
        self._executor = executor
        self._policy_reader = policy_reader

    async def execute(
        self,
        request: ActivityRequest,
        context: ActivityContext,
    ) -> ActivityOutcome:
        if self._isolated is not None and await self._isolated.active(context):
            return await self._isolated.remediation(context)
        if getattr(context.run, "source_entity_type", None) == "evaluation_isolated_case":
            raise ValueError("environment_binding_missing")
        if request.input_ref is None:
            return ActivityOutcome.failed(failure_code="ACTIVITY_INPUT_MISSING")
        payload = await self._objects.load_input(
            key=request.input_ref,
            expected_digest=request.input_digest,
        )
        remediation_id = payload.get("remediation_id")
        session_id = payload.get("session_id")
        if not isinstance(remediation_id, str) or not isinstance(session_id, str):
            return ActivityOutcome.failed(failure_code="REMEDIATION_INPUT_INVALID")
        scope = (
            OwnerScope.personal(context.owner_user_id)
            if context.owner_user_id
            else OwnerScope.team("execution-kernel", context.team_id or "")
        )
        # The verdict in the digest-bound Run input marks a policy-evaluated
        # proposal; Runs admitted before remediations were evaluated have none
        # and keep their approved send.
        governed = (
            payload.get("policy_decision") is not None
            or POLICY_UNAVAILABLE_MARKER in request.input_payload
        )
        remediation = None
        if governed or self._effects is not None:
            remediation = await self._executor.get(remediation_id, scope)
        if remediation is None or not await self._already_sent(remediation, context):
            denied = await self._before_first_send(
                request, payload, remediation, context, remediation_id, governed=governed
            )
            if denied is not None:
                return denied
            denied = await self._plan_unchanged(
                payload, request.input_payload, remediation_id, scope, context
            )
            if denied is not None:
                return denied
            if remediation is not None and actuator_argument_leaks(remediation):
                # P4-06: refused before the effect journal records any dispatch,
                # so the operation is definitely not sent (never ``unknown``).
                reject = getattr(self._executor, "reject_credential_leak", None)
                if reject is not None:
                    await reject(remediation_id, scope)
                return ActivityOutcome(
                    status="failed",
                    failure_code=CREDENTIAL_LEAK_BLOCKED,
                    public_data={"status": "not_sent", "reason": "credential_leak"},
                )
        if self._effects is not None:
            operation_id = UUID(remediation.actuator_operation_id)
            spec = EffectOperationSpec(
                operation_id=operation_id,
                invocation_id=operation_id,
                run_id=context.run.run_id,
                activity_id=request.activity_id,
                generation=request.generation,
                provider_identity="ops-actuator",
                provider_locator={
                    "remediation_id": remediation_id,
                    "action": remediation.action.value,
                },
                contract_digest=remediation.actuator_capability_hash,
                arguments_digest=remediation.actuator_payload_digest,
                target_digest=sha256(
                    canonical_json_bytes(
                        {
                            "cluster": remediation.actuator_target_ref,
                            "uid": remediation.actuator_target_uid,
                            "namespace": remediation.target_namespace,
                            "workload": remediation.target_workload,
                            "kind": remediation.target_kind.lower(),
                        }
                    )
                ).hexdigest(),
                idempotency_key=remediation.idempotency_key,
                capability="dedupe_resolve",
                output_schema={
                    "type": "object",
                    "required": ["after_observation"],
                    "properties": {"after_observation": {"type": "object"}},
                },
            )

            async def send():
                return await self._executor.execute(
                    remediation_id,
                    session_id,
                    context.idempotency_key,
                    scope,
                    policy=context.run.policy_snapshot.common.activity,
                    persist_outcome=False,
                )

            def interpret(value):
                state = (value.get("actuator_receipt") or {}).get("state", "unknown")
                complete = (
                    value
                    if state == "applied" and isinstance(value.get("after_observation"), dict)
                    else None
                )
                return state, complete

            outcome = await self._effects.invoke(spec, context, send, interpret=interpret)
            # Formal effect commit precedes the Patrol/read-side recheck projection.
            result = outcome.result or {
                "status": "unknown",
                "actuator_operation_id": str(operation_id),
            }
            if outcome.state == "not_applied":
                result["status"] = "failed"
            await self._executor.apply_effect_fact(
                remediation_id,
                scope,
                state=outcome.state,
                result=outcome.result,
                receipt=result.get("actuator_receipt"),
            )
        else:
            result = await self._executor.execute(
                remediation_id,
                session_id,
                context.idempotency_key,
                scope,
                policy=context.run.policy_snapshot.common.activity,
            )
        result_ref = await self._objects.put_result(
            request.activity_id, result, run_id=context.run.run_id
        )
        status = result.get("status")
        if status in {"unknown", "executing"}:
            return ActivityOutcome(
                status="unknown",
                failure_code="REMEDIATION_OUTCOME_UNKNOWN",
                result_ref=result_ref,
                public_data={"operation_id": result.get("actuator_operation_id")},
            )
        if status in {"failed", "cancelled"}:
            return ActivityOutcome(
                status="failed",
                failure_code=result.get("error_code") or "REMEDIATION_NOT_APPLIED",
                result_ref=result_ref,
            )
        if status not in {"executed", "verified"}:
            return ActivityOutcome.unknown(failure_code="REMEDIATION_RESULT_INVALID")
        return ActivityOutcome.succeeded(
            result_ref=result_ref,
            result_summary=str(result.get("status") or "executed"),
        )

    async def _already_sent(self, remediation, context: ActivityContext) -> bool:
        """The one send already happened (or may have): recovery, not a new send."""
        if remediation.status in _SEND_CLAIMED:
            return True
        if self._effects is None or not remediation.actuator_operation_id:
            return False
        try:
            row = await self._effects.store.get(
                operation_id=UUID(remediation.actuator_operation_id),
                run_id=context.run.run_id,
                scope=context.run.owner_scope,
            )
        except NotFoundError:
            return False
        # ``prepared`` has not dispatched: the deny checks still apply.
        return (row.get("body") or {}).get("state", "prepared") != "prepared"

    async def _before_first_send(
        self,
        request: ActivityRequest,
        payload: dict,
        remediation,
        context: ActivityContext,
        remediation_id: str,
        *,
        governed: bool,
    ) -> ActivityOutcome | None:
        """Operations switch, kill switch and second evaluation; ``None`` lets it send."""
        active = await self._policy_reader.active_operations(
            require_fresh=True,
            now=utc_now(),
        )
        if active.revision.policy.patrol.remediation is not PatrolRemediationMode.ENABLED:
            return ActivityOutcome.failed(failure_code="POLICY_DENIED")
        kill_switch = active.revision.policy.kill_switch
        for killed in (context.run.run_id, _patrol_execution_run(payload)):
            if killed is not None and kill_switch.matches(tool_name=None, run_id=killed):
                # Kill switch on this remediation execution Run or on the patrol
                # execution Run that proposed it (never the patrol run row):
                # never contact the actuator.
                logger.warning(
                    "kill switch denied run_id=%s remediation=%s matched=run_ids",
                    killed,
                    remediation_id,
                )
                return _not_sent(KILL_SWITCH)
        if POLICY_UNAVAILABLE_MARKER in request.input_payload:
            # The planner could not read the recorded verdict.
            return _not_sent(POLICY_UNAVAILABLE)
        if not governed:
            return None
        return await self._second_evaluation(payload, remediation, context)

    async def _plan_unchanged(
        self,
        payload: dict,
        step_input: dict,
        remediation_id: str,
        scope: OwnerScope,
        context: ActivityContext,
    ) -> ActivityOutcome | None:
        """Send-time recompute of the approved Actuator plan (P4-04).

        ``None`` lets the send proceed (or there is no approved plan). The
        approved plan is the one admitted with the Run, or -- after a changed
        plan was re-approved (decision ⑪) -- the step input's ``approved_plan``,
        which the aggregate checked against that re-approval. A changed plan is
        ``TOOL_PREVIEW_CHANGED`` (not sent) with the recomputed plan card the
        re-approval binds; a recompute that fails is a retryable
        ``TOOL_PREPARATION_FAILED``, never drift.
        """
        approved = step_input.get("approved_plan") or payload.get("plan_preview")
        if not isinstance(approved, dict) or approved.get("status") != "ready":
            return None
        changes = approved.get("preview_changes")
        try:
            await self._executor.verify_plan(
                remediation_id,
                scope,
                approved,
                policy=context.run.policy_snapshot.common.activity,
                # The change after the last allowed re-approval fails the Run
                # (TOOL_PREVIEW_UNSTABLE): nothing is re-approved then.
                reapprovable=(changes if isinstance(changes, int) else 0) + 1
                < PREVIEW_CHANGE_LIMIT,
            )
        except RemediationPlanChanged as changed:
            return ActivityOutcome(
                status="failed",
                failure_code=TOOL_PREVIEW_CHANGED,
                public_data={
                    "status": "not_sent",
                    "reason": "preview_changed",
                    "drift": changed.reason,
                    **({"plan_preview": changed.plan_card} if changed.plan_card else {}),
                },
            )
        except Exception:  # a failed recompute never sends and is retried
            logger.warning(
                "remediation %s plan recompute failed; not sent", remediation_id, exc_info=True
            )
            return ActivityOutcome.failed(failure_code="TOOL_PREPARATION_FAILED")
        return None

    async def _second_evaluation(
        self, payload: dict, remediation, context: ActivityContext
    ) -> ActivityOutcome | None:
        """Send-time verdict against the recorded one; ``None`` lets the send proceed."""
        try:
            recorded = PolicyDecision.model_validate(payload["policy_decision"])
        except (ValidationError, TypeError, KeyError):
            return _not_sent(POLICY_UNAVAILABLE)
        if (remediation.policy_tier, remediation.policy_revision_digest) != (
            recorded.tier,
            recorded.policy_revision_digest,
        ):
            return ActivityOutcome.failed(failure_code="POLICY_DRIFT")
        if self._policy_evaluation is None:
            return _not_sent(POLICY_UNAVAILABLE)
        current = await self._policy_evaluation.evaluate_remediation(
            remediation=remediation,
            snapshot=context.run.policy_snapshot,
            finding_level=str(payload.get("finding_level") or ""),
            execution_run_id=context.run.run_id,
            # The propose-time inputs: the Run's workspace and the proposer.
            scope=context.run.owner_scope,
            requester_user_id=remediation.created_by,
        )
        if current.reason in {KILL_SWITCH, POLICY_UNAVAILABLE}:
            return _not_sent(current.reason)
        if policy_drifted(recorded, current):
            return ActivityOutcome.failed(failure_code="POLICY_DRIFT")
        if current.outcome == "deny":
            return _not_sent(current.reason or "POLICY_DENIED")
        return None


__all__ = ["RemediationActivityHandler"]
