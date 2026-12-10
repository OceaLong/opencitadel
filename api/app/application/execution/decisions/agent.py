"""Pure multi-round model/tool decisions for Agent Runs."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from uuid import UUID

from app.application.execution import activity_types
from app.application.execution.decisions.base import (
    activity_identity,
    activity_result,
    command,
    fail_for_activity,
    lifecycle_command,
    request_activity,
    result_refs,
    settled_status,
)
from app.application.execution.decisions.context import context_enabled, context_gate
from app.application.execution.decisions.tool_intent import (
    RenewalStep,
    approval_gate,
    input_identity,
    invalid_tool_decision,
    parse_tool_call,
    preview_cycle,
    preview_gate,
    resolve_renewal,
    tool_call_input_payload,
    tool_call_public_data,
    tool_renewals,
)
from app.domain.execution.commands import JsonValue
from app.domain.execution.context import RunExecutionContext
from app.domain.execution.run import RunState


def next_agent_command(
    state: RunState,
    context: RunExecutionContext,
    *,
    outcomes: Mapping[UUID, dict[str, JsonValue]],
    now: datetime,
):
    handled, lifecycle = lifecycle_command(state)
    if handled:
        return lifecycle
    policy = context.policy_snapshot.family_policy
    if policy.kind != "agent":
        raise ValueError("Agent decision requires Agent Run policy")
    max_iterations = policy.agent.max_iterations
    max_retries = policy.agent.max_retries
    timeout = context.policy_snapshot.common.activity.tool_timeout_seconds
    input_ref, input_digest = input_identity(state)

    retrieval_id = activity_identity(state, "retrieval:0")
    retrieval_status = settled_status(state, retrieval_id)
    if retrieval_status is None:
        return request_activity(
            state,
            activity_id=retrieval_id,
            activity_type=activity_types.RETRIEVAL_SEARCH,
            now=now,
            timeout_seconds=timeout,
            input_ref=input_ref,
            input_digest=input_digest,
            input_payload={},
        )
    if retrieval_status != "succeeded":
        return fail_for_activity(
            state,
            retrieval_status,
            activity_id=retrieval_id,
            max_retries=max_retries,
        )

    # Only definitions with the new context protocol count tool rounds separately
    # from the final, tools-disabled answer. Historical definitions keep their cap.
    final_answer = context_enabled(context.definition_manifest)
    for round_index in range(max_iterations + int(final_answer)):
        allow_tools = round_index < max_iterations
        model_key = f"model:{round_index}"
        model_id = activity_identity(state, model_key)
        model_status = settled_status(state, model_id)
        if model_status is None:
            prepared = context_gate(
                state,
                context,
                outcomes=outcomes,
                round_index=round_index,
                allow_tools=allow_tools,
                now=now,
            )
            if prepared.pending:
                return prepared.command
            return request_activity(
                state,
                activity_id=model_id,
                activity_type=activity_types.MODEL_CALL,
                now=now,
                timeout_seconds=timeout,
                input_ref=input_ref,
                input_digest=input_digest,
                input_payload={
                    "allow_tools": allow_tools,
                    **(
                        {"context_ref": prepared.result_ref, "context_digest": prepared.digest}
                        if prepared.result_ref
                        else {"history_refs": result_refs(state)}
                    ),
                    "round": round_index,
                },
            )
        if model_status != "succeeded":
            return fail_for_activity(
                state,
                model_status,
                activity_id=model_id,
                max_retries=max_retries,
            )
        model_result = activity_result(state, model_id, outcomes=outcomes)
        if model_result is None:
            return command(
                state,
                "FailRun",
                {"failure_code": "MODEL_RESULT_MISSING", "retryable": False},
            )
        model_ref, _, decision_data = model_result
        catalog = decision_data.get("catalog")
        catalog_fingerprint = catalog.get("fingerprint") if isinstance(catalog, dict) else None
        calls = decision_data.get("tool_calls", [])
        if not isinstance(calls, list):
            return invalid_tool_decision(state)
        if not calls:
            return command(state, "CompleteRun", {"result_ref": model_ref})
        if not allow_tools:
            return invalid_tool_decision(state)
        if not final_answer and round_index + 1 >= max_iterations:
            return command(
                state,
                "FailRun",
                {"failure_code": "AGENT_ITERATION_LIMIT", "retryable": False},
            )
        if len(calls) > 16:
            return invalid_tool_decision(state)
        for call_index, raw_call in enumerate(calls):
            call = parse_tool_call(raw_call)
            if call is None:
                return invalid_tool_decision(state)
            if call.subject is not None and call.subject.originating_activity_id != model_id:
                return invalid_tool_decision(state)
            tool_key = f"tool:{round_index}:{call_index}:{call.call_id}"
            tool_id = activity_identity(state, tool_key)
            renewals = tool_renewals(state, tool_id)
            if renewals:
                renewed = resolve_renewal(
                    state,
                    call,
                    tool_key,
                    renewals,
                    outcomes=outcomes,
                    now=now,
                    timeout_seconds=timeout,
                    input_ref=input_ref,
                    input_digest=input_digest,
                )
                if isinstance(renewed, RenewalStep):
                    return renewed.command
                call, tool_id, tool_key = renewed.call, renewed.activity_id, renewed.tool_key
            # P4 decision ⑪: a send that found a changed preview is re-approved
            # under the next preview cycle's identities.
            cycle = preview_cycle(state, tool_key=tool_key, activity_id=tool_id)
            tool_id, tool_key = cycle.activity_id, cycle.tool_key
            tool_status = settled_status(state, tool_id)
            if tool_status is None:
                preview = preview_gate(
                    state,
                    call,
                    outcomes=outcomes,
                    now=now,
                    timeout_seconds=timeout,
                    input_ref=input_ref,
                    input_digest=input_digest,
                    parent_activity_id=model_id,
                    cycle=cycle,
                )
                gate = approval_gate(
                    state,
                    call,
                    tool_key=tool_key,
                    activity_id=tool_id,
                    stop_on_refusal=True,
                    preview=preview,
                )
                if gate.request is not None:
                    return gate.request
                declined = gate.verdict == "declined_with_feedback"
                if gate.verdict not in {None, "approved"} and not declined:
                    # Rejected/expired: the aggregate ends the Run; never execute.
                    return None
                input_payload = tool_call_input_payload(
                    round_index=round_index,
                    call=call,
                    arguments=gate.arguments,
                    catalog_fingerprint=catalog_fingerprint,
                    approval_feedback="" if declined else gate.approval_feedback,
                    subject=gate.subject,
                    preview_denied=gate.preview_denied,
                )
                if declined:
                    # The model still needs one result per call: the tool.call
                    # Activity settles it as TOOL_DECLINED without sending.
                    input_payload["approval_declined"] = {
                        "feedback": _declined_feedback(state, tool_id)
                    }
                return request_activity(
                    state,
                    activity_id=tool_id,
                    parent_activity_id=model_id,
                    invocation_id=gate.subject.invocation_id if gate.subject else None,
                    subject_digest=gate.subject.digest if gate.subject else None,
                    activity_type=activity_types.TOOL_CALL,
                    now=now,
                    timeout_seconds=timeout,
                    input_ref=input_ref,
                    input_digest=input_digest,
                    input_payload=input_payload,
                    public_data=tool_call_public_data(call, gate.arguments),
                )
            if tool_status != "succeeded":
                return fail_for_activity(
                    state,
                    tool_status,
                    activity_id=tool_id,
                    max_retries=max_retries,
                )
    return command(
        state,
        "FailRun",
        {"failure_code": "AGENT_ITERATION_LIMIT", "retryable": False},
    )


def _declined_feedback(state: RunState, activity_id: UUID) -> str:
    """The latest ``declined_with_feedback`` note on an approval of this call."""
    approvals = [
        approval_id
        for approval_id, subject_activity_id in state.approval_activities
        if subject_activity_id == activity_id
    ]
    decisions = {
        approval_id: feedback
        for approval_id, decision, feedback in state.approval_decisions
        if decision == "declined_with_feedback"
    }
    notes = [decisions[item] for item in approvals if item in decisions]
    return notes[-1] if notes else ""


__all__ = ["next_agent_command"]
