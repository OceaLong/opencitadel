"""P4-A07 (后半): an approval declined on expiry becomes a TOOL_DECLINED result.

``governance.on_expire = decline_with_feedback`` records the expired approval as
``declined_with_feedback`` ("approval expired") and resumes the Run. Both Agent
planner paths then hand the declined call back to the model instead of running
it: the v3 round reuses the phase-3 ``TOOL_DECLINED`` placeholder; the v2
planner settles the call through its ``tool.call`` Activity, which returns
``TOOL_DECLINED`` without preparing or sending anything.
"""

from __future__ import annotations

import json
from datetime import timedelta
from uuid import UUID

import pytest

from app.application.execution.activities.tool_call import ToolCallActivityHandler
from app.application.execution.activity_inputs import ActivityObjectStore
from app.application.execution.decisions.base import approval_identity, command
from app.domain.execution.activity import ActivityContext, ActivityRequest
from app.domain.execution.run import (
    APPROVAL_EXPIRY_FEEDBACK,
    InvalidRunTransitionError,
    RunStatus,
)
from app.domain.runtime_policy import (
    AgentExecutionPolicy,
    ExecutionPolicy,
    GovernanceExecutionPolicy,
)
from app.infrastructure.execution.context_round_results import placeholder_body
from tests.app.application.execution.test_agent_v3_decisions import (
    _apply,
    _declared,
    _model_zero,
    _next,
    _settle,
    _subject,
    _tool_id,
    _v3_state_after_model,
    ro,
    write,
)
from tests.app.application.execution.test_family_decisions import NOW
from tests.app.application.execution.test_policy_evaluation import _Storage
from tests.app.execution_test_support import run_execution_context_for

DECLINE = ExecutionPolicy(
    agent=AgentExecutionPolicy(retrieval_mode="always"),
    governance=GovernanceExecutionPolicy(on_expire="decline_with_feedback"),
)


def _expire(state, approval_id: UUID, *, batch_id: UUID | None = None):
    expiry = command(
        state,
        "ExpireApproval",
        {"approval_id": str(approval_id), "batch_id": str(batch_id) if batch_id else None},
    )
    return _apply(state, expiry)


def test_v2_planner_settles_an_expired_call_as_declined_without_sending():
    state, outcomes = _v3_state_after_model([write("b")], policy=DECLINE, version=2)
    request = _next(state, outcomes)
    assert request.command_type == "RequestApproval"
    state = _apply(state, request)
    approval_id = approval_identity(state, "tool:0:0:b")
    assert (state.status, state.wait_reason) == (RunStatus.WAITING, "approval")

    state = _expire(state, approval_id)
    assert state.status == RunStatus.RUNNING
    assert state.approval_decisions == (
        (approval_id, "declined_with_feedback", APPROVAL_EXPIRY_FEEDBACK),
    )

    declined = _next(state, outcomes)
    assert declined.command_type == "RequestActivity"
    assert declined.payload["activity_type"] == "tool.call"
    assert declined.payload["activity_id"] == str(_tool_id(state, 0, 0, "b"))
    payload = declined.payload["input_payload"]
    assert payload["approval_declined"] == {"feedback": APPROVAL_EXPIRY_FEEDBACK}
    # The reviewer's note is not a clarification pick for the tool.
    assert "approval_feedback" not in payload
    # The aggregate admits the declined call (the marker proves the decline).
    requested = _apply(state, declined)
    assert _tool_id(state, 0, 0, "b") in requested.active_activity_ids


def test_v2_declined_marker_without_a_declined_approval_is_refused():
    state, outcomes = _v3_state_after_model([ro("a")], policy=DECLINE, version=2)
    request = _next(state, outcomes)
    assert request.payload["activity_type"] == "tool.call"
    forged = request.model_copy(
        update={
            "payload": {
                **request.payload,
                "input_payload": {
                    **request.payload["input_payload"],
                    "approval_declined": {"feedback": "x"},
                },
            }
        }
    )
    with pytest.raises(InvalidRunTransitionError, match="no declined approval"):
        _apply(state, forged)


def test_v3_round_expired_call_reuses_the_tool_declined_placeholder():
    arguments = {"key": "value"}
    subject = _subject("b", "write", arguments, _model_zero())
    gated = {**write("b"), "arguments": arguments, "subject": subject.model_dump(mode="json")}
    state, outcomes, declaration = _declared([ro("a"), gated], policy=DECLINE)
    state = _settle(state, _tool_id(state, 0, 0, "a"), outcomes)
    waiting = _next(state, outcomes)
    assert waiting.command_type == "WaitRun"
    state = _apply(state, waiting)
    batch_id = UUID(declaration.payload["batch_id"])

    state = _expire(state, batch_id, batch_id=batch_id)
    assert state.status == RunStatus.RUNNING
    following = _next(state, outcomes)
    # The declined call never runs; the next model turn is prepared.
    assert following.payload["activity_type"] == "context.prepare"
    assert following.payload["input_payload"]["round"] == 1
    gated = _tool_id(state, 0, 1, "b")
    assert placeholder_body(state, gated, gated) == {
        "success": False,
        "failure_kind": "TOOL_DECLINED",
        "message": APPROVAL_EXPIRY_FEEDBACK,
    }


class _NeverInvoked:
    async def invoke(self, *args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("a declined call must never reach the tool")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("marker", "message"),
    [
        ({"feedback": APPROVAL_EXPIRY_FEEDBACK}, APPROVAL_EXPIRY_FEEDBACK),
        ({"feedback": ""}, "The reviewer declined this tool call; it was not executed."),
    ],
)
async def test_tool_call_activity_returns_tool_declined_without_sending(marker, message):
    objects = ActivityObjectStore(_Storage())
    run = run_execution_context_for("agent")
    input_ref, input_digest = await objects.put_input(run.run_id, {"input": "x"})
    request = ActivityRequest(
        activity_id=UUID(int=102),
        activity_type="tool.call",
        aggregate_type="run",
        aggregate_id=str(run.run_id),
        generation=0,
        timeout_at=NOW + timedelta(minutes=5),
        input_ref=input_ref,
        input_digest=input_digest,
        input_payload={
            "round": 0,
            "tool_call": {"call_id": "b", "name": "write", "arguments": {"q": "b"}},
            "policy_decision": {
                "outcome": "require_approval",
                "tier": "T1",
                "policy_revision_digest": "sha256:" + "1" * 64,
                "policy_input_digest": "sha256:" + "2" * 64,
                "reason": None,
                "matched_policy_ids": [],
                "self_approval_permitted": False,
            },
            "approval_declined": marker,
        },
    )
    handler = ToolCallActivityHandler(objects=objects, tools=_NeverInvoked())
    context = ActivityContext(
        worker_id="worker",
        claim_generation=1,
        idempotency_key="claim",
        owner_user_id="user-1",
        team_id=None,
        run=run,
    )
    outcome = await handler.execute(request, context)
    assert outcome.status == "succeeded"
    content = json.loads(outcome.public_data["content"])
    assert content["success"] is False
    assert content["failure_kind"] == "TOOL_DECLINED"
    assert content["message"] == message
    assert outcome.public_data["status"] == "failed"
