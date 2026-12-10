"""Durable execution of one previously persisted and governed tool call."""

import json

from jsonschema import Draft202012Validator
from pydantic_core import to_jsonable_python

from app.application.execution import activity_types
from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.decisions.context import context_enabled
from app.application.execution.invocation_contracts import load_contract
from app.application.execution.loaded_skills import with_loaded_skills
from app.application.execution.tool_catalog import ExecutionToolCatalog
from app.application.ports.inference_dispatch import auxiliary_activity_context
from app.application.ports.mcp_ports import (
    MCP_TASK_RECEIPT,
    InvocationRef,
    McpTaskRef,
    mcp_invocation,
)
from app.application.ports.trace_context import (
    RootRunResolver,
    resolve_root_run_id,
    trace_context,
)
from app.domain.evaluation.errors import ReplayMismatch
from app.domain.execution.activity import (
    ActivityContext,
    ActivityOutcome,
    ActivityRequest,
)
from app.domain.execution.effect import EffectOperationSpec
from app.domain.execution.run import TERMINAL_STATUSES
from app.domain.execution.tool_contract import (
    ToolApprovalSubject,
    ToolContractChanged,
    ToolPreparationFailed,
)
from app.domain.external.sandbox_fault import SandboxFault
from app.domain.models.tool_result import ToolResult
from app.domain.services.policy.model import POLICY_DENIED, POLICY_UNAVAILABLE, PolicyDecision
from app.domain.services.tools.capability_policy import CapabilityDeniedError
from app.domain.services.tools.code_execute_tool import CODE_EXECUTE_PACK
from app.domain.services.tools.errors import ToolInvocationError
from app.domain.services.tools.plan_tool import PLAN_CALL_INPUT

# Send-time ``ToolContractChanged`` reasons that are policy denials, not drift.
# Send-time denials the model sees as a policy_denied result (shared with child_run.start).
SEND_TIME_DENIALS = {"kill_switch": "KILL_SWITCH", "policy_unavailable": POLICY_UNAVAILABLE}
# Same wording as the v3 round placeholder (context_round_results).
_DECLINED_DEFAULT = "The reviewer declined this tool call; it was not executed."
_NOT_APPLIED_DEFAULT = "The tool call was not performed; it is safe to call it again."
# Native packs whose trusted adapter classifies each send (``effect_outcome``).
OUTCOME_CLASSIFYING_PACKS = frozenset({CODE_EXECUTE_PACK})
# An experimental MCP Task outlived its in-lease polling budget: the journal
# holds its id and the Activity is claimed again after this delay.
MCP_TASK_RETRY_SECONDS = 5.0


def _effect_interpreter(output_schema):
    """``EffectService.invoke`` outcome mapping for a journaled tool send.

    A trusted pack may classify its own send (``_effect_outcome``, set only by
    the catalog adapter): ``applied`` journals its typed result even when it
    reports a failure (e.g. a code_execute script that exited 1), and
    ``not_applied`` proves nothing ran (the script never started). Without a
    classification, only ``success: true`` is applied; anything else stays
    unknown (unchanged default).
    """

    def interpret(result):
        if isinstance(result, dict) and "_effect_outcome" in result:
            outcome = result["_effect_outcome"]
            clean = {key: value for key, value in result.items() if key != "_effect_outcome"}
            Draft202012Validator(output_schema).validate(clean)
            if outcome in {"applied", "not_applied"}:
                return outcome, clean
            return "unknown", None
        Draft202012Validator(output_schema).validate(result)
        if isinstance(result, dict) and result.get("success") is True:
            return "applied", result
        return "unknown", None

    return interpret


class ToolCallActivityHandler:
    activity_type = activity_types.TOOL_CALL
    # Recovery is selected per Invocation: proven native safety or a durable
    # journal that can recover without repeating an uncertain transport call.
    idempotent = False

    def __init__(
        self,
        *,
        objects: ActivityObjectStore,
        tools: ExecutionToolCatalog,
        replay=None,
        execution_usage=None,
        effects=None,
        root_run_resolver: RootRunResolver | None = None,
        runs=None,
    ) -> None:
        # Run status reads (``status_for_run``): an MCP Task is cancelled at
        # its server only when the Run really ended (P3-10).
        self._runs = runs
        self._execution_usage = execution_usage
        # None: the claim's own Run is the trace root (FakeStore tests).
        self._root_runs = root_run_resolver
        self._replay = replay
        self._objects = objects
        self._tools = tools
        self._effects = effects

    def _run_ended_check(self, context: ActivityContext):
        """Reads whether this Activity's Run is terminal (None without a reader)."""
        if self._runs is None:
            return None

        async def run_ended() -> bool:
            status = await self._runs.status_for_run(
                run_id=context.run.run_id, owner_scope=context.run.owner_scope
            )
            return status in TERMINAL_STATUSES

        return run_ended

    async def recovery_safe(self, request, run):
        if self._replay is not None and await self._replay.recovery_safe(request, run):
            return True
        raw_subject = request.input_payload.get("subject")
        if not isinstance(raw_subject, dict):
            return False
        try:
            subject = ToolApprovalSubject.model_validate(raw_subject)
            contract = await load_contract(
                self._objects,
                subject,
                call=request.input_payload["tool_call"],
                request=request,
                bounded=context_enabled(run.definition_manifest),
                read_limit=(
                    run.definition_manifest.context_policy.read_bytes
                    if context_enabled(run.definition_manifest)
                    else 65536
                ),
            )
            return contract.recovery_safe or (
                contract.requires_operation
                and self._effects is not None
                and callable(getattr(self._effects, "recover", None))
            )
        except (ValueError, KeyError, TypeError):
            return False

    async def execute(self, request, context):
        with auxiliary_activity_context(self._execution_usage, request, context):
            return await self._execute(request, context)

    async def _execute(
        self,
        request: ActivityRequest,
        context: ActivityContext,
    ) -> ActivityOutcome:
        if request.input_ref is None:
            return ActivityOutcome.failed(failure_code="ACTIVITY_INPUT_MISSING")
        bounded = context_enabled(context.run.definition_manifest)
        read_limit = context.run.definition_manifest.context_policy.read_bytes if bounded else 65536
        load = self._objects.load_input_bounded if bounded else self._objects.load_input
        payload = await load(
            key=request.input_ref,
            expected_digest=request.input_digest,
            **({"limit": read_limit} if bounded else {}),
        )
        if isinstance(payload, dict):
            # Only the kernel's tool-call input may name a plan base: a loaded
            # (Run input) payload never carries one through.
            payload = {key: value for key, value in payload.items() if key != PLAN_CALL_INPUT}
        if isinstance(payload, dict) and "plan_base" in request.input_payload:
            # P3-08: a plan call builds on the planner's round and expected base.
            payload = {
                **payload,
                PLAN_CALL_INPUT: {
                    "round": request.input_payload.get("round"),
                    "plan_base": request.input_payload.get("plan_base"),
                },
            }
        # P3-11: only the planner's request names loaded skills (never Run input).
        payload = with_loaded_skills(payload, request.input_payload)
        raw_call = request.input_payload.get("tool_call")
        if not isinstance(raw_call, dict):
            return ActivityOutcome.failed(failure_code="TOOL_CALL_INVALID")
        call_id = raw_call.get("call_id")
        name = raw_call.get("name")
        arguments = raw_call.get("arguments")
        if not isinstance(call_id, str) or not call_id.strip():
            return ActivityOutcome.failed(failure_code="TOOL_CALL_INVALID")
        if not isinstance(name, str) or not name.strip():
            return ActivityOutcome.failed(failure_code="TOOL_CALL_INVALID")
        if not isinstance(arguments, dict):
            return ActivityOutcome.failed(failure_code="TOOL_CALL_INVALID")
        expected_fingerprint = request.input_payload.get("catalog_fingerprint")
        if not isinstance(expected_fingerprint, str):
            expected_fingerprint = None
        # The reviewer's approval feedback (e.g. the option picked on a
        # clarification card) rides along for tools that declare a receiving
        # parameter; the catalog routes it data-driven.
        approval_feedback = request.input_payload.get("approval_feedback")
        if not isinstance(approval_feedback, str) or not approval_feedback:
            approval_feedback = None
        # Definite argument errors may be model-correctable. Contract or
        # authorization drift is no-send waiting; a sent write with uncertain
        # outcome belongs to the effect journal and never becomes a tool error.
        subject = None
        raw_decision = request.input_payload.get("policy_decision")
        try:
            policy_decision = (
                PolicyDecision.model_validate(raw_decision) if raw_decision is not None else None
            )
        except ValueError:
            return ActivityOutcome.failed(failure_code="TOOL_CALL_INVALID")
        declined = request.input_payload.get("approval_declined")
        preview_denied = request.input_payload.get("preview_denied")
        try:
            if declined is not None:
                # declined_with_feedback (reviewer or approval expiry): never
                # prepared or sent; the model sees TOOL_DECLINED and the note.
                # The aggregate admits this marker only for a declined approval.
                note = declined.get("feedback") if isinstance(declined, dict) else None
                result = _failed_tool_result(
                    note if isinstance(note, str) and note else _DECLINED_DEFAULT,
                    failure_kind="TOOL_DECLINED",
                )
            elif preview_denied is not None:
                # P4-04 PREVIEW_REQUIRED: a T2 under require_preview without a
                # usable preview. Never approved, prepared or sent; the
                # aggregate admits this marker only under that frozen policy.
                result = _failed_tool_result("PREVIEW_REQUIRED", failure_kind="policy_denied")
            elif policy_decision is not None and policy_decision.outcome == "deny":
                # T3: the frozen verdict denies the call. No catalog build, no
                # send; the model sees POLICY_DENIED (or POLICY_UNAVAILABLE).
                result = _failed_tool_result(
                    policy_decision.reason or POLICY_DENIED, failure_kind="policy_denied"
                )
            elif self._replay is not None and await self._replay.active(context):
                result = await self._replay.tool(request, context)
                # Recorded output is never trusted kernel state.
                if isinstance(result, dict):
                    result = {k: v for k, v in result.items() if k != "_kernel_state"}
            else:
                bound = {}
                recovered = None
                resume_task = None
                raw_subject = request.input_payload.get("subject")
                if isinstance(raw_subject, dict):
                    try:
                        subject = ToolApprovalSubject.model_validate(raw_subject)
                        contract = await load_contract(
                            self._objects,
                            subject,
                            call=raw_call,
                            request=request,
                            bounded=bounded,
                            read_limit=read_limit,
                        )
                    except ToolContractChanged:
                        raise
                    except (ValueError, TypeError, KeyError) as error:
                        raise ToolContractChanged("invocation_binding_invalid") from error
                    bound = {"invocation": subject, "contract": contract}
                    if policy_decision is not None:
                        bound["policy_decision"] = policy_decision
                    if contract.requires_operation:
                        if self._effects is None:
                            raise ToolContractChanged("effect_service_required")
                        spec = EffectOperationSpec(
                            operation_id=subject.invocation_id,
                            invocation_id=subject.invocation_id,
                            run_id=context.run.run_id,
                            activity_id=request.activity_id,
                            generation=request.generation,
                            provider_identity=contract.pack,
                            provider_locator={
                                "connector_id": contract.connector_id,
                                "tool_name": contract.name,
                                "tool_call_id": subject.tool_call_id,
                            },
                            contract_digest=contract.digest,
                            arguments_digest=subject.arguments_digest,
                            target_digest=subject.target_digest,
                            idempotency_key=f"inv:{subject.invocation_id}",
                            capability=contract.effect_contract.capability,
                            output_schema=contract.output_schema,
                        )

                        # Packs that classify their own send outcome (code_execute)
                        # journal it; every other tool keeps the default mapping.
                        classified = (
                            {"interpret": _effect_interpreter(spec.output_schema)}
                            if contract.pack in OUTCOME_CLASSIFYING_PACKS
                            else {}
                        )

                        async def execute(send, preflight):
                            return await self._effects.invoke(
                                spec, context, send, preflight=preflight, **classified
                            )

                        bound["execute"] = execute
                        # A receipt can commit before CompleteActivity. Read it
                        # before rediscovery: later catalog/permission changes
                        # must neither repeat the call nor erase its outcome.
                        recovered = await self._effects.recover(spec, context)
                        if recovered is not None and recovered.state == "pending":
                            # P3-10: an MCP Task the journal names is still
                            # running. Resume polling it (never call again).
                            resume_task = McpTaskRef.from_receipt(
                                getattr(recovered, "pending_task", None)
                            )
                            if (
                                resume_task is None
                                or _mcp_invocation(context, request, subject) is None
                            ):
                                return ActivityOutcome.unknown(
                                    failure_code="EXTERNAL_OUTCOME_UNKNOWN"
                                )
                            task_receipt = resume_task.receipt()

                            async def execute(send, preflight):
                                # Already dispatched: no preflight, no new send.
                                return await self._effects.resume(
                                    spec, context, send, task=task_receipt, **classified
                                )

                            bound["execute"] = execute
                            recovered = None
                if recovered is not None:
                    result = recovered
                else:
                    # Outbound MCP/A2A calls carry the traceparent of the
                    # execute_tool span the projector derives for this call.
                    with (
                        trace_context(
                            root_run_id=await resolve_root_run_id(
                                self._root_runs, context.run.run_id
                            ),
                            **_tool_span_identity(subject, request),
                        ),
                        # P3-10: MCP input requests raised during this send are
                        # bound to this Run, invocation and Activity, and expire
                        # with the Activity's business deadline.
                        mcp_invocation(
                            _mcp_invocation(
                                context,
                                request,
                                subject,
                                resume_task=resume_task,
                                run_ended=self._run_ended_check(context),
                            )
                        ),
                    ):
                        try:
                            result = await self._tools.invoke(
                                payload,
                                context,
                                name=name,
                                arguments=arguments,
                                expected_fingerprint=expected_fingerprint,
                                approval_feedback=approval_feedback,
                                **bound,
                            )
                        except ToolPreparationFailed:
                            if resume_task is None:
                                raise
                            # The Task was sent: a catalog fault only delays polling.
                            return ActivityOutcome.deferred(
                                retry_after_seconds=MCP_TASK_RETRY_SECONDS
                            )
                        except (ToolContractChanged, ToolInvocationError, CapabilityDeniedError):
                            if resume_task is None:
                                raise
                            # Sent, but no longer followable here: verify, never re-send.
                            return ActivityOutcome.unknown(failure_code="EXTERNAL_OUTCOME_UNKNOWN")
                if bound.get("execute") is not None:
                    if result.state == "pending" and result.pending_task:
                        # The MCP Task outlived this lease's polling budget:
                        # its id is journaled; the next claim resumes polling.
                        return ActivityOutcome.deferred(retry_after_seconds=MCP_TASK_RETRY_SECONDS)
                    if result.state == "not_applied" and result.sandbox_fault:
                        # The target sandbox could not be provisioned (first
                        # claim or journal recovery alike): typed terminal fault.
                        raise SandboxFault(
                            result.sandbox_fault["code"], result.sandbox_fault["diagnostic"]
                        )
                    if result.state == "not_applied":
                        # Proven not performed (e.g. a code_execute script that
                        # never started): the model sees a failed result and may
                        # simply call again; nothing waits for verification.
                        result = (
                            result.result
                            if isinstance(result.result, dict)
                            else _failed_tool_result(
                                _NOT_APPLIED_DEFAULT, failure_kind="not_applied"
                            )
                        )
                    elif result.state != "applied" or result.result is None:
                        return ActivityOutcome.unknown(failure_code="EXTERNAL_OUTCOME_UNKNOWN")
                    else:
                        result = result.result
        except ToolPreparationFailed:
            return ActivityOutcome.failed(failure_code="TOOL_PREPARATION_FAILED")
        except ToolContractChanged as exc:
            if exc.reason == "credential_leak":
                # P4-06: the arguments carry a credential pattern; nothing was
                # sent and the arguments are not echoed anywhere.
                return ActivityOutcome(
                    status="failed",
                    failure_code="CREDENTIAL_LEAK_BLOCKED",
                    public_data={"status": "not_sent", "tool_name": name},
                )
            if exc.reason in SEND_TIME_DENIALS:
                # Live kill switch (or its unreadable Operations Policy) at send
                # time: nothing was sent; the model sees the denial like a
                # frozen T3 verdict. Not drift, not retried.
                result = _failed_tool_result(
                    SEND_TIME_DENIALS[exc.reason], failure_kind="policy_denied"
                )
            elif exc.reason == "preview_changed":
                # P4-04: the recomputed preview differs from the approved one
                # (e.g. the file changed since): nothing was sent.
                return ActivityOutcome(
                    status="failed",
                    failure_code="TOOL_PREVIEW_CHANGED",
                    public_data={
                        "status": "not_sent",
                        "contract_drift": {
                            "reason": "preview_changed",
                            "tool_name": name,
                            "subject_digest": subject.digest if subject else None,
                        },
                    },
                )
            elif exc.reason == "policy_drift":
                return ActivityOutcome(
                    status="failed",
                    failure_code="POLICY_DRIFT",
                    public_data={
                        "status": "not_sent",
                        "contract_drift": {
                            "reason": "policy_drift",
                            "tool_name": name,
                            "subject_digest": subject.digest if subject else None,
                        },
                    },
                )
            else:
                return ActivityOutcome(
                    status="failed",
                    failure_code="TOOL_AUTHORIZATION_CHANGED"
                    if exc.reason.startswith("authorization")
                    else "TOOL_CONTRACT_CHANGED",
                    public_data={
                        "status": "not_sent",
                        "contract_drift": {
                            "reason": "authorization_changed"
                            if exc.reason.startswith("authorization")
                            else "contract_changed",
                            "tool_name": name,
                            "subject_digest": subject.digest if subject else None,
                        },
                    },
                )
        except ReplayMismatch:
            return ActivityOutcome.failed(failure_code=ReplayMismatch.code)
        except SandboxFault as fault:
            # The sandbox could not be provisioned (e.g. its RuntimeClass is
            # missing): nothing was sent and a retry cannot fix it, so the Run
            # gets a typed terminal failure carrying the operator diagnostic.
            return ActivityOutcome(
                status="failed",
                failure_code=fault.code,
                public_data={
                    "status": "not_sent",
                    "tool_name": name,
                    "sandbox_fault": {"code": fault.code, "diagnostic": fault.diagnostic},
                },
            )
        except ToolInvocationError as exc:
            result = _failed_tool_result(str(exc), failure_kind=exc.kind)
        except CapabilityDeniedError as exc:
            result = _failed_tool_result(str(exc), failure_kind="capability_denied")
        result = dict(result)
        resource_evidence = result.pop("_context_resource_evidence", None)
        # Trusted kernel state (e.g. tool_search hits) set only by the catalog
        # adapter: planner input, never part of the model-visible tool result.
        kernel_state = result.pop("_kernel_state", None)
        # Effect classification is journal input only, never model-visible.
        result.pop("_effect_outcome", None)
        result.pop(MCP_TASK_RECEIPT, None)
        content = json.dumps(result, ensure_ascii=False, sort_keys=True)
        result_body = {
            "kind": "tool",
            "message": {
                "role": "tool",
                "tool_call_id": call_id,
                "name": name,
                "content": content,
            },
        }
        if bounded and resource_evidence is not None:
            from app.domain.execution.context_resources import ContextResourceEvidence

            result_body["resource_evidence"] = ContextResourceEvidence.model_validate(
                resource_evidence
            ).model_dump(mode="json")
        definition = context.run.definition_manifest
        indexed_context = definition is not None and any(
            item.activity_type == activity_types.CONTEXT_PREPARE for item in definition.handlers
        )
        result_ref = (
            await self._objects.put_context_result(
                request.activity_id, result_body, run=context.run
            )
            if indexed_context
            else await self._objects.put_result(
                request.activity_id, result_body, run_id=context.run.run_id
            )
        )
        return ActivityOutcome.succeeded(
            result_ref=result_ref,
            result_summary=content[:4096],
            decision_data={"kernel_state": kernel_state}
            if isinstance(kernel_state, dict)
            else None,
            public_data={
                "kind": "tool",
                "tool_call_id": call_id,
                "name": name,
                "arguments": arguments,
                "status": "completed" if result.get("success") is True else "failed",
                "content": content[:16_384],
            },
        )


def _mcp_invocation(
    context: ActivityContext,
    request: ActivityRequest,
    subject: ToolApprovalSubject | None,
    *,
    resume_task: McpTaskRef | None = None,
    run_ended=None,
) -> InvocationRef | None:
    """The invocation MCP input requests bind to; None for evaluation Runs.

    Evaluation Runs never prompt a person: a server request raised there is
    unbindable and declined (replayed Runs serve the recorded result instead).
    """
    if str(getattr(context.run, "source_entity_type", "") or "").startswith("evaluation_"):
        return None
    return InvocationRef(
        run_id=context.run.run_id,
        invocation_id=subject.invocation_id if subject is not None else request.activity_id,
        activity_id=request.activity_id,
        deadline=request.timeout_at,
        scope_key=(
            f"team:{context.team_id}" if context.team_id else f"user:{context.owner_user_id}"
        ),
        resume_task=resume_task,
        run_ended=run_ended,
    )


def _tool_span_identity(
    subject: ToolApprovalSubject | None, request: ActivityRequest
) -> dict[str, str]:
    """Same identity the GenAI deriver uses for the ``execute_tool`` span."""
    if subject is not None:
        return {"kind": "invocation", "identity": str(subject.invocation_id)}
    return {"kind": "activity", "identity": str(request.activity_id)}


def _failed_tool_result(message: str, *, failure_kind: str) -> dict:
    """失败的 tool result，与成功路径的 ToolResult 序列化形状同构。"""
    encoded = to_jsonable_python(
        ToolResult(success=False, message=message, failure_kind=failure_kind)
    )
    assert isinstance(encoded, dict)
    return encoded


__all__ = ["SEND_TIME_DENIALS", "ToolCallActivityHandler"]
