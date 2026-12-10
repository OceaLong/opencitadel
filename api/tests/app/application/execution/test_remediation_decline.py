"""A declined remediation approval never executes the remediation step.

``declined_with_feedback`` -- by a reviewer or by ``on_expire`` -- on the
remediation Run's approval ends the Run with ``CancelRun{approval_declined}``.
No ``remediation.execute`` Activity is ever requested, so the actuator is never
contacted and no effect operation is journaled; the projector then marks the
proposal cancelled with ``error_code = approval_declined`` (not_sent).
"""

from __future__ import annotations

from uuid import UUID

import pytest

from app.application.execution.decisions.base import PLAN_STEP_DECLINED, command
from app.domain.execution.family import RunFamily
from app.domain.execution.run import APPROVAL_EXPIRY_FEEDBACK, RunStatus
from app.domain.runtime_policy import ExecutionPolicy, GovernanceExecutionPolicy
from tests.app.application.execution.test_agent_v3_decisions import _apply
from tests.app.application.execution.test_family_decisions import _next, _state


def _requested(policy: ExecutionPolicy | None = None):
    state = _state(RunFamily.REMEDIATION, policy=policy)
    request = _next(state)
    assert request.command_type == "RequestApproval"
    state = _apply(state, request)
    assert (state.status, state.wait_reason) == (RunStatus.WAITING, "approval")
    return state, UUID(request.payload["approval_id"])


def _assert_declined_and_never_sent(state) -> None:
    following = _next(state)
    assert following.command_type == "CancelRun"
    assert following.payload == {"reason": PLAN_STEP_DECLINED}
    ended = _apply(state, following)
    assert ended.status == RunStatus.CANCELLED
    # No remediation.execute Activity was ever requested or settled, so the
    # actuator was never contacted and nothing entered the effect journal.
    assert ended.activity_generations == ()
    assert ended.settled_activities == ()
    assert ended.effect_operations == ()
    assert _next(ended) is None


def test_human_declined_remediation_is_never_executed() -> None:
    state, approval_id = _requested()
    decided = _apply(
        state,
        command(
            state,
            "DecideApproval",
            {
                "approval_id": str(approval_id),
                "decision": "declined_with_feedback",
                "actor_user_id": "reviewer-1",
                "feedback": "not during the release freeze",
                "expected_subject_digest": None,
                "batch_id": None,
                "revoked_approvers": [],
            },
        ),
    )
    assert decided.status == RunStatus.RUNNING
    _assert_declined_and_never_sent(decided)


def test_expired_remediation_under_decline_is_never_executed() -> None:
    policy = ExecutionPolicy(
        governance=GovernanceExecutionPolicy(on_expire="decline_with_feedback")
    )
    state, approval_id = _requested(policy)
    expired = _apply(
        state, command(state, "ExpireApproval", {"approval_id": str(approval_id), "batch_id": None})
    )
    assert expired.status == RunStatus.RUNNING
    assert expired.approval_decisions == (
        (approval_id, "declined_with_feedback", APPROVAL_EXPIRY_FEEDBACK),
    )
    _assert_declined_and_never_sent(expired)


@pytest.mark.parametrize("decision", ["approved"])
def test_approved_remediation_still_executes(decision: str) -> None:
    state, approval_id = _requested()
    approved = _apply(
        state,
        command(
            state,
            "DecideApproval",
            {
                "approval_id": str(approval_id),
                "decision": decision,
                "actor_user_id": "reviewer-1",
                "feedback": "",
                "expected_subject_digest": None,
                "batch_id": None,
                "revoked_approvers": [],
            },
        ),
    )
    request = _next(approved)
    assert request.command_type == "RequestActivity"
    assert request.payload["activity_type"] == "remediation.execute"
