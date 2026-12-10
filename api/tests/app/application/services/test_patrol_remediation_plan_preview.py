"""Remediation plan preview (P4-A25 preview part, P4-04).

Propose asks the Ops Actuator for a read-only ``plan_operation``; the plan
(digest, capability hash, target, planned patch, impact summary) enters the
digest-bound Run input, i.e. the approval subject. Before the one send the
plan is recomputed: a different capability hash or plan digest is
``TOOL_PREVIEW_CHANGED`` (not sent, not retried); a recompute that fails is a
retryable no-send preparation fault, never drift.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.application.execution.activities.remediation import RemediationActivityHandler
from app.application.execution.decisions import next_command
from app.application.execution.run_context import run_execution_context
from app.application.services.patrol_remediation_service import (
    PatrolRemediationService,
    RemediationPlanChanged,
    RemediationPlanUnavailable,
)
from app.domain.errors import ConflictError
from app.domain.execution.family import RunFamily
from app.domain.execution.run import InvalidRunTransitionError
from app.domain.models.patrol import PatrolRemediationAction, PatrolRemediationStatus
from app.domain.runtime_policy import ActivityExecutionPolicy, ExecutionPolicy
from app.domain.runtime_policy.execution import GovernanceExecutionPolicy
from app.interfaces.schemas.patrol import PatrolRemediationResponse
from tests.app.application.execution.test_tool_preview import _apply
from tests.app.application.services.test_patrol_remediation_policy import (
    _REQUEST,
    NOW,
    SCOPE,
    TEAM_SCOPE,
    _context,
    _evaluation,
    _Objects,
    _operations,
    _recorded,
    _remediation_state,
    _stored_remediation,
)
from tests.app.application.services.test_patrol_remediation_service import Repo, Uow
from tests.app.application_test_support import NoopGovernanceMetrics
from tests.app.infrastructure.execution.test_approval_preview_projection import (
    _values as _projected,
)
from tests.app.patrol_actuator_support import (
    capabilities,
    plan_digest,
    plan_envelope,
    target_identity,
)
from tests.runtime_policy_support import MutablePolicyReader


def _reader(tiers="baseline", *, require_preview=False) -> MutablePolicyReader:
    return MutablePolicyReader(
        execution=ExecutionPolicy(
            governance=GovernanceExecutionPolicy(tiers=tiers, require_preview=require_preview)
        ),
        operations=_operations(),
    )


def _service(repo, reader, *, plan=None, plan_error=None, admission=None):
    actuator = SimpleNamespace(
        get_capabilities=AsyncMock(return_value=capabilities()),
        get_target=AsyncMock(side_effect=target_identity),
        get_operation=AsyncMock(return_value={"state": "unknown"}),
        plan_operation=AsyncMock(return_value=plan, side_effect=plan_error),
    )
    service = PatrolRemediationService(
        lambda: Uow(repo),
        actuator_client=actuator,
        patrol_run_service=SimpleNamespace(trigger_recheck=AsyncMock()),
        run_admission_service=admission or SimpleNamespace(admit=AsyncMock(return_value=uuid4())),
        policy_reader=reader,
        governance_metrics=NoopGovernanceMetrics(),
        policy_evaluation=_evaluation(reader),
    )
    return service, actuator


# --------------------------------------------------------------------------- propose


@pytest.mark.asyncio
async def test_propose_binds_plan_digest_into_approval_subject():
    repo = Repo()
    plan = plan_envelope()
    admission = SimpleNamespace(admit=AsyncMock(return_value=uuid4()))
    service, actuator = _service(repo, _reader(), plan=plan, admission=admission)

    remediation = await service.propose(
        repo.k8s_finding.id, PatrolRemediationAction.RESTART_WORKLOAD, {}, SCOPE, "user-1"
    )

    call = actuator.plan_operation.await_args.kwargs
    assert (call["action"], call["namespace"], call["workload"], call["kind"]) == (
        "restart_workload",
        "opencitadel",
        "api",
        "deployment",
    )
    assert call["parameters"] == {}
    # The Run input is digest-bound: the approval subject covers the plan.
    bound = admission.admit.await_args.kwargs["private_input"]["plan_preview"]
    assert bound["status"] == "ready"
    assert bound["plan_digest"] == plan["plan_digest"]
    assert bound["capability_hash"] == plan["capability_hash"] == "capability-v1"
    assert bound["planned_patch"] == plan["planned_patch"]
    assert bound["impact_summary"] == plan["impact_summary"]
    assert bound["target"]["uid"] == "uid-api-1"
    # The approver's card shows the same plan; the stored row does not carry it.
    assert remediation.plan_preview == bound
    response = PatrolRemediationResponse.from_domain(remediation)
    assert response.plan_preview.plan_digest == plan["plan_digest"]
    assert "plan_preview" not in remediation.model_dump()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "plan",
    [
        {**plan_envelope(), "plan_digest": "0" * 64},  # digest does not cover the shown plan
        plan_envelope(uid="uid-other"),  # not the identity being approved
        plan_envelope(capability_hash="capability-v2"),  # not the captured baseline
        {**plan_envelope(), "plan_digest": None, "error_code": "NO_ROLLBACK_REVISION"},
    ],
)
async def test_unusable_plan_is_preview_unavailable_but_t1_stays_approvable(plan):
    repo = Repo()
    admission = SimpleNamespace(admit=AsyncMock(return_value=uuid4()))
    service, _ = _service(repo, _reader(), plan=plan, admission=admission)

    remediation = await service.propose(
        repo.k8s_finding.id, PatrolRemediationAction.RESTART_WORKLOAD, {}, SCOPE, "user-1"
    )

    bound = admission.admit.await_args.kwargs["private_input"]["plan_preview"]
    assert bound["status"] == "preview_unavailable"
    assert "plan_digest" not in bound
    assert remediation.plan_preview == bound


@pytest.mark.asyncio
async def test_unreachable_plan_at_propose_is_preview_unavailable_not_an_error():
    repo = Repo()
    admission = SimpleNamespace(admit=AsyncMock(return_value=uuid4()))
    service, _ = _service(
        repo, _reader(), plan_error=ConnectionError("actuator down"), admission=admission
    )

    await service.propose(
        repo.k8s_finding.id, PatrolRemediationAction.RESTART_WORKLOAD, {}, SCOPE, "user-1"
    )

    bound = admission.admit.await_args.kwargs["private_input"]["plan_preview"]
    assert bound == {"status": "preview_unavailable", "reason": "plan_unavailable"}


@pytest.mark.asyncio
async def test_t2_under_require_preview_without_a_plan_is_denied_preview_required():
    repo = Repo()
    admission = SimpleNamespace(admit=AsyncMock(return_value=uuid4()))
    service, _ = _service(
        repo,
        _reader("template", require_preview=True),
        plan_error=ConnectionError("actuator down"),
        admission=admission,
    )

    with pytest.raises(ConflictError) as raised:
        await service.propose(
            repo.k8s_finding.id,
            PatrolRemediationAction.ROLLBACK_WORKLOAD,
            {},
            TEAM_SCOPE,
            "user-1",
        )

    assert "PREVIEW_REQUIRED" in str(raised.value)
    admission.admit.assert_not_awaited()
    assert repo.remediations == {}


@pytest.mark.asyncio
async def test_t2_under_require_preview_with_a_plan_is_admitted():
    repo = Repo()
    plan = plan_envelope("rollback_workload", patch={"spec": {"template": {"$patch": "replace"}}})
    admission = SimpleNamespace(admit=AsyncMock(return_value=uuid4()))
    service, _ = _service(
        repo, _reader("template", require_preview=True), plan=plan, admission=admission
    )

    remediation = await service.propose(
        repo.k8s_finding.id, PatrolRemediationAction.ROLLBACK_WORKLOAD, {}, TEAM_SCOPE, "user-1"
    )

    assert remediation.plan_preview["plan_digest"] == plan["plan_digest"]
    admission.admit.assert_awaited_once()


@pytest.mark.asyncio
async def test_t1_under_require_preview_without_a_plan_stays_approvable():
    repo = Repo()
    admission = SimpleNamespace(admit=AsyncMock(return_value=uuid4()))
    service, _ = _service(
        repo,
        _reader("template", require_preview=True),
        plan_error=ConnectionError("actuator down"),
        admission=admission,
    )

    await service.propose(
        repo.k8s_finding.id, PatrolRemediationAction.RESTART_WORKLOAD, {}, SCOPE, "user-1"
    )

    admission.admit.assert_awaited_once()


# --------------------------------------------------------------------------- send-time recompute


async def _approved(repo, plan):
    service, actuator = _service(repo, _reader(), plan=plan)
    remediation = await service.propose(
        repo.k8s_finding.id, PatrolRemediationAction.RESTART_WORKLOAD, {}, SCOPE, "user-1"
    )
    return service, actuator, remediation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "drifted",
    [
        plan_envelope(capability_hash="capability-v2"),  # Actuator baseline changed
        {**plan_envelope(), "plan_digest": None, "error_code": "TARGET_NOT_FOUND"},
    ],
)
async def test_baseline_drift_or_refused_plan_fails_the_unsent_proposal(drifted):
    """Nothing to re-approve: the frozen baseline (or the Actuator) refuses the send."""
    repo = Repo()
    service, actuator, remediation = await _approved(repo, plan_envelope())
    actuator.plan_operation.return_value = drifted

    with pytest.raises(RemediationPlanChanged) as raised:
        await service.verify_plan(
            remediation.id,
            SCOPE,
            remediation.plan_preview,
            policy=ActivityExecutionPolicy(),
        )

    assert raised.value.plan_card is None
    stored = repo.remediations[remediation.id]
    assert (stored.status, stored.error_code) == (
        PatrolRemediationStatus.FAILED,
        "TOOL_PREVIEW_CHANGED",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "drifted",
    [
        plan_envelope(generation=2),  # workload spec changed since approval
        plan_envelope(template_sha256="u" * 64),  # image/env/command/resources edited
    ],
)
async def test_plan_drift_before_execute_raises_tool_preview_changed_with_the_new_plan(drifted):
    """Decision ⑪: the proposal stays sendable; the Run re-approves the new plan."""
    repo = Repo()
    service, actuator, remediation = await _approved(repo, plan_envelope())
    actuator.plan_operation.return_value = drifted

    with pytest.raises(RemediationPlanChanged) as raised:
        await service.verify_plan(
            remediation.id,
            SCOPE,
            remediation.plan_preview,
            policy=ActivityExecutionPolicy(),
        )

    card = raised.value.plan_card
    assert card["status"] == "ready"
    assert card["plan_digest"] == drifted["plan_digest"] != remediation.plan_preview["plan_digest"]
    assert len(card["summary"]) <= 2048
    assert repo.remediations[remediation.id].status == PatrolRemediationStatus.PROPOSED

    # A re-approved plan carries no capability hash: its digest covers it.
    await service.verify_plan(
        remediation.id,
        SCOPE,
        {"status": "ready", "plan_digest": drifted["plan_digest"], "preview_changes": 1},
        policy=ActivityExecutionPolicy(),
    )
    # At the change limit nothing is re-approved: the unsent proposal fails.
    actuator.plan_operation.return_value = plan_envelope(generation=3)
    with pytest.raises(RemediationPlanChanged) as final:
        await service.verify_plan(
            remediation.id,
            SCOPE,
            {"status": "ready", "plan_digest": drifted["plan_digest"]},
            policy=ActivityExecutionPolicy(),
            reapprovable=False,
        )
    assert final.value.plan_card is None
    assert repo.remediations[remediation.id].status == PatrolRemediationStatus.FAILED


@pytest.mark.asyncio
async def test_unchanged_plan_passes_the_send_time_recompute():
    repo = Repo()
    service, _, remediation = await _approved(repo, plan_envelope())

    await service.verify_plan(
        remediation.id, SCOPE, remediation.plan_preview, policy=ActivityExecutionPolicy()
    )

    assert repo.remediations[remediation.id].status == PatrolRemediationStatus.PROPOSED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        ConnectionError("actuator unreachable"),
        {**plan_envelope(), "plan_digest": None, "error_code": "K8S_ERROR"},
    ],
)
async def test_failed_recompute_is_not_drift_and_leaves_the_proposal_sendable(fault):
    repo = Repo()
    service, actuator, remediation = await _approved(repo, plan_envelope())
    if isinstance(fault, Exception):
        actuator.plan_operation.side_effect = fault
    else:
        actuator.plan_operation.return_value = fault

    with pytest.raises((ConnectionError, RemediationPlanUnavailable)) as raised:
        await service.verify_plan(
            remediation.id, SCOPE, remediation.plan_preview, policy=ActivityExecutionPolicy()
        )

    assert not isinstance(raised.value, RemediationPlanChanged)
    assert repo.remediations[remediation.id].status == PatrolRemediationStatus.PROPOSED


# --------------------------------------------------------------------------- Activity


async def _send(verify):
    remediation = _stored_remediation()
    recorded = await _recorded(remediation)
    remediation.policy_tier = recorded.tier
    remediation.policy_revision_digest = recorded.policy_revision_digest
    payload = {
        "remediation_id": remediation.id,
        "session_id": "session-1",
        "policy_decision": recorded.model_dump(mode="json"),
        "finding_level": "critical",
        "plan_preview": {"status": "ready", "plan_digest": "d" * 64, "capability_hash": "c"},
    }
    reader = MutablePolicyReader(execution=ExecutionPolicy(), operations=_operations())
    executor = AsyncMock()
    executor.get.return_value = remediation
    executor.execute.return_value = {"status": "executed"}
    executor.verify_plan.side_effect = verify
    handler = RemediationActivityHandler(
        objects=_Objects(payload),
        executor=executor,
        policy_reader=reader,
        policy_evaluation=_evaluation(reader),
    )
    return await handler.execute(_REQUEST, _context()), executor


@pytest.mark.asyncio
async def test_activity_maps_plan_drift_to_tool_preview_changed_without_sending():
    outcome, executor = await _send(RemediationPlanChanged("plan_digest"))

    assert (outcome.status, outcome.failure_code) == ("failed", "TOOL_PREVIEW_CHANGED")
    assert outcome.public_data["status"] == "not_sent"
    executor.execute.assert_not_awaited()
    approved = executor.verify_plan.await_args.args[2]
    assert approved["plan_digest"] == "d" * 64


@pytest.mark.asyncio
async def test_activity_maps_failed_recompute_to_a_retryable_preparation_fault():
    outcome, executor = await _send(ConnectionError("actuator unreachable"))

    assert (outcome.status, outcome.failure_code) == ("failed", "TOOL_PREPARATION_FAILED")
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_activity_sends_once_after_an_unchanged_recompute():
    outcome, executor = await _send(None)

    assert outcome.status == "succeeded"
    executor.verify_plan.assert_awaited_once()
    executor.execute.assert_awaited_once()


# --------------------------------------------------------------------------- approval card

SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


async def _workflow(plan=None, plan_error=None) -> dict:
    repo = Repo()
    admission = SimpleNamespace(admit=AsyncMock(return_value=uuid4()))
    service, _ = _service(repo, _reader(), plan=plan, plan_error=plan_error, admission=admission)
    await service.propose(
        repo.k8s_finding.id, PatrolRemediationAction.RESTART_WORKLOAD, {}, SCOPE, "user-1"
    )
    return admission.admit.await_args.kwargs["workflow"]


def _request(workflow: dict):
    state = _remediation_state(workflow)
    command = next_command(state, run_execution_context(state), outcomes=None, now=NOW)
    assert command.command_type == "RequestApproval"
    return state, command


@pytest.mark.asyncio
async def test_remediation_step_approval_carries_the_bound_plan_preview():
    plan = {**plan_envelope(), "impact_summary": f"Restart api; token {SECRET}"}
    workflow = await _workflow(plan)

    # The Run's semantic payload carries the plan digest and a redacted summary.
    card = workflow["plan_preview"]
    assert card["status"] == "ready"
    assert card["plan_digest"] == plan["plan_digest"]
    assert SECRET not in card["summary"]
    assert plan["plan_digest"][:12] in card["summary"]
    assert "deployment/api" in card["summary"]
    assert "restarted-at" in card["summary"]  # planned patch

    state, command = _request(workflow)
    assert command.payload["preview_status"] == "ready"
    assert command.payload["preview_digest"] == plan["plan_digest"]
    assert command.payload["preview_summary"] == card["summary"]
    _, accepted = _apply(state, command)
    requested = accepted.events[-1]
    assert requested.event_type == "ApprovalRequested"
    assert requested.public_payload["preview_status"] == "ready"
    assert requested.public_payload["preview_digest"] == plan["plan_digest"]
    assert SECRET not in requested.public_payload["preview_summary"]


@pytest.mark.asyncio
async def test_remediation_step_approval_without_a_plan_is_preview_unavailable():
    workflow = await _workflow(plan_error=ConnectionError("down"))
    state, command = _request(workflow)
    assert (command.payload["preview_status"], command.payload["preview_digest"]) == (
        "preview_unavailable",
        None,
    )
    assert command.payload["preview_summary"] is None
    _, accepted = _apply(state, command)
    assert accepted.events[-1].public_payload["preview_status"] == "preview_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("binding", ["mismatched", "absent", "not_ready"])
async def test_unbound_ready_step_preview_is_rejected(binding):
    workflow = await _workflow(plan_envelope())
    state, command = _request(workflow)
    if binding == "mismatched":
        payload = {**command.payload, "preview_digest": "e" * 64}
    else:
        payload = command.payload
        semantic = dict(workflow)
        if binding == "absent":
            semantic.pop("plan_preview")
        else:
            semantic["plan_preview"] = {**semantic["plan_preview"], "status": "preview_unavailable"}
        state = _remediation_state(semantic)
    with pytest.raises(InvalidRunTransitionError):
        _apply(state, command.model_copy(update={"payload": payload}))


@pytest.mark.asyncio
async def test_a_ready_preview_without_a_subject_is_rejected_outside_remediation():
    workflow = await _workflow(plan_envelope())
    state, command = _request(workflow)
    other = state.model_copy(update={"family": RunFamily.AUTOMATION})
    with pytest.raises(InvalidRunTransitionError):
        _apply(other, command)


@pytest.mark.asyncio
async def test_inbox_projection_shows_the_redacted_plan_summary():
    plan = {**plan_envelope(), "impact_summary": f"Restart api; token {SECRET}"}
    state, command = _request(await _workflow(plan))
    _, accepted = _apply(state, command)
    payload = accepted.events[-1].public_payload

    values = await _projected(payload)

    assert values["preview_status"] == "ready"
    assert plan["plan_digest"][:12] in values["preview_summary"]
    assert SECRET not in values["preview_summary"]


@pytest.mark.asyncio
async def test_propose_response_plan_copy_is_redacted():
    patch = {"spec": {"template": {"metadata": {"annotations": {"note": f"token {SECRET}"}}}}}
    plan = {**plan_envelope(patch=patch), "impact_summary": f"Restart api; token {SECRET}"}
    plan["before_snapshot"] = {**plan["before_snapshot"], "note": SECRET}
    plan["plan_digest"] = plan_digest(
        plan["action"], plan["target"], plan["capability_hash"], plan["before_snapshot"], patch
    )
    repo = Repo()
    admission = SimpleNamespace(admit=AsyncMock(return_value=uuid4()))
    service, _ = _service(repo, _reader(), plan=plan, admission=admission)

    remediation = await service.propose(
        repo.k8s_finding.id, PatrolRemediationAction.RESTART_WORKLOAD, {}, SCOPE, "user-1"
    )

    response = PatrolRemediationResponse.from_domain(remediation).model_dump_json()
    assert SECRET not in response
    assert remediation.plan_preview["plan_digest"] == plan["plan_digest"]
    # The approval binding keeps the exact plan.
    bound = admission.admit.await_args.kwargs["private_input"]["plan_preview"]
    assert bound["plan_digest"] == plan["plan_digest"]
