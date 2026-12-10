"""Remediation family behind the policy evaluation entry (Task 8, P4-A25 evaluation part).

Propose evaluates the remediation against the governance the remediation Run
will freeze; the tier goes into the proposal, the Run input and the approval
request. The remediation Activity evaluates again before any actuator contact
and refuses a different verdict (POLICY_DRIFT). Fail closed throughout.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.application.execution.activities.remediation import RemediationActivityHandler
from app.application.execution.decisions import next_command
from app.application.execution.policy_evaluation import PolicyEvaluationService
from app.application.execution.run_context import run_execution_context
from app.application.services.patrol_remediation_service import PatrolRemediationService
from app.domain.errors import BadRequestError, ConflictError, NotFoundError
from app.domain.execution.activity import ActivityContext, ActivityRequest
from app.domain.execution.run import RunFamily, RunState, RunStatus
from app.domain.models.patrol import (
    PatrolRemediation,
    PatrolRemediationAction,
    PatrolRemediationStatus,
    patrol_actuator_payload_digest,
)
from app.domain.models.scope import OwnerScope
from app.domain.runtime_policy import (
    CedarPolicyRevision,
    ExecutionPolicy,
    KillSwitchPolicy,
    OperationsPolicy,
    PatrolOperationsPolicy,
    PatrolRemediationMode,
    RuntimePolicyUnavailableError,
)
from app.domain.runtime_policy.execution import GovernanceExecutionPolicy
from app.domain.runtime_policy.snapshot import derive_run_policy_snapshot
from app.domain.services.policy.model import PolicyDecision, RiskTier
from app.infrastructure.models.patrol import PatrolRemediationModel
from tests.app.application.services.test_patrol_remediation_service import Repo, Uow
from tests.app.application_test_support import NoopGovernanceMetrics
from tests.app.execution_test_support import run_execution_context_for, run_policy_snapshot_json
from tests.app.patrol_actuator_support import capabilities, target_identity
from tests.runtime_policy_support import MutablePolicyReader

SCOPE = OwnerScope.personal("user-1")
# A T2 needs two approvers besides the requester, so only a team can hold one.
TEAM_SCOPE = OwnerScope.team("user-1", "team-1")
NOW = datetime(2026, 8, 24, 12, tzinfo=UTC)
MISSING_REVISION = "sha256:" + "9" * 64


class _NoRevisions:
    async def get_cedar(self, digest: str) -> CedarPolicyRevision:
        raise RuntimePolicyUnavailableError(f"{digest} missing")


def _execution(tiers: str = "baseline", cedar: str | None = None) -> ExecutionPolicy:
    return ExecutionPolicy(
        governance=GovernanceExecutionPolicy(tiers=tiers, cedar_revision_digest=cedar)
    )


def _operations(mode=PatrolRemediationMode.ENABLED, **switch) -> OperationsPolicy:
    return OperationsPolicy(
        patrol=PatrolOperationsPolicy(remediation=mode),
        kill_switch=KillSwitchPolicy(**switch),
    )


def _reader(tiers: str = "baseline", *, cedar: str | None = None, **ops) -> MutablePolicyReader:
    return MutablePolicyReader(execution=_execution(tiers, cedar), operations=_operations(**ops))


def _evaluation(reader: MutablePolicyReader) -> PolicyEvaluationService:
    return PolicyEvaluationService(cedar_revisions=_NoRevisions(), operations=reader)


def _service(repo: Repo, reader, *, evaluation="default", admission=None):
    actuator = SimpleNamespace(
        get_capabilities=AsyncMock(return_value=capabilities()),
        get_target=AsyncMock(side_effect=target_identity),
        get_operation=AsyncMock(return_value={"state": "unknown"}),
    )
    return PatrolRemediationService(
        lambda: Uow(repo),
        actuator_client=actuator,
        patrol_run_service=SimpleNamespace(trigger_recheck=AsyncMock()),
        run_admission_service=admission or SimpleNamespace(admit=AsyncMock(return_value=uuid4())),
        policy_reader=reader,
        governance_metrics=NoopGovernanceMetrics(),
        policy_evaluation=_evaluation(reader) if evaluation == "default" else evaluation,
    )


async def _propose(service, repo, action=PatrolRemediationAction.RESTART_WORKLOAD, scope=SCOPE):
    return await service.propose(repo.k8s_finding.id, action, {}, scope, "user-1")


def _remediation_state(semantic: dict, *, tiers: str = "baseline") -> RunState:
    return RunState(
        run_id=UUID("50000000-0000-0000-0000-000000000008"),
        family=RunFamily.REMEDIATION,
        source_entity_type="session",
        source_entity_id="session-1",
        semantic_payload={"input_ref": "object://input", "input_digest": "a" * 64, **semantic},
        policy_snapshot=run_policy_snapshot_json(RunFamily.REMEDIATION, policy=_execution(tiers)),
        status=RunStatus.RUNNING,
        stream_version=2,
        owner_user_id="user-1",
        correlation_id=UUID(int=9),
    )


def _plan(semantic: dict):
    state = _remediation_state(semantic)
    return next_command(state, run_execution_context(state), outcomes=None, now=NOW)


# --------------------------------------------------------------------------- propose


@pytest.mark.asyncio
async def test_rollback_evaluates_t2_irreversible_under_template_t1_under_baseline():
    tiers = {}
    for governance in ("baseline", "template"):
        repo = Repo()
        admission = SimpleNamespace(admit=AsyncMock(return_value=uuid4()))
        service = _service(repo, _reader(governance), admission=admission)

        remediation = await _propose(
            service, repo, PatrolRemediationAction.ROLLBACK_WORKLOAD, scope=TEAM_SCOPE
        )

        stored = repo.remediations[remediation.id]
        request = admission.admit.await_args.kwargs
        recorded = PolicyDecision.model_validate(request["workflow"]["policy_decision"])
        assert request["private_input"]["policy_decision"] == request["workflow"]["policy_decision"]
        assert recorded.outcome == "require_approval"
        assert (stored.policy_tier, stored.policy_revision_digest) == (
            recorded.tier,
            recorded.policy_revision_digest,
        )
        # The approval request carries the tier.
        command = _plan(request["workflow"])
        assert command.command_type == "RequestApproval"
        assert command.payload["tier"] == recorded.tier
        assert command.payload["policy_revision_digest"] == recorded.policy_revision_digest
        assert command.payload["policy_input_digest"] == recorded.policy_input_digest
        tiers[governance] = recorded.tier
    assert tiers == {"baseline": RiskTier.T1, "template": RiskTier.T2}


@pytest.mark.asyncio
async def test_irreversible_remediation_evaluates_t2_under_the_template():
    repo = Repo()
    service = _service(repo, _reader("template"))
    rollback = await _propose(
        service, repo, PatrolRemediationAction.ROLLBACK_WORKLOAD, scope=TEAM_SCOPE
    )
    assert rollback.policy_tier == RiskTier.T2
    # Restart and scale stay T1 under the same template.
    for action, params in (
        (PatrolRemediationAction.RESTART_WORKLOAD, {}),
        (PatrolRemediationAction.SCALE_WORKLOAD, {"replicas": 2}),
    ):
        repo = Repo()
        service = _service(repo, _reader("template"))
        item = await service.propose(repo.k8s_finding.id, action, params, SCOPE, "user-1")
        assert item.policy_tier == RiskTier.T1


@pytest.mark.asyncio
async def test_personal_t2_remediation_is_denied_quorum_unsatisfiable_at_propose():
    repo = Repo()
    admission = SimpleNamespace(admit=AsyncMock(return_value=uuid4()))
    service = _service(repo, _reader("template"), admission=admission)
    with pytest.raises(ConflictError, match="QUORUM_UNSATISFIABLE"):
        await _propose(service, repo, PatrolRemediationAction.ROLLBACK_WORKLOAD)
    # Denied before anything is saved or admitted: no approval is ever requested.
    assert repo.remediations == {}
    admission.admit.assert_not_awaited()


@pytest.mark.asyncio
async def test_restart_is_t1_and_equivalent_to_current_single_approval():
    repo = Repo()
    admission = SimpleNamespace(admit=AsyncMock(return_value=uuid4()))
    service = _service(repo, _reader("baseline"), admission=admission)

    remediation = await _propose(service, repo)

    assert remediation.policy_tier == RiskTier.T1
    workflow = admission.admit.await_args.kwargs["workflow"]
    governed = _plan(workflow)
    legacy = _plan({})  # a Run admitted before this change: today's single approval
    assert governed.command_type == legacy.command_type == "RequestApproval"
    for key in ("approval_id", "subject_activity_id", "approval_kind", "subject_label"):
        assert governed.payload[key] == legacy.payload[key]
    assert governed.payload["tier"] == "T1"
    assert legacy.payload["tier"] is None


@pytest.mark.asyncio
async def test_remediation_mode_disabled_skips_policy_evaluation():
    repo = Repo()
    evaluation = SimpleNamespace(evaluate_remediation=AsyncMock())
    admission = SimpleNamespace(admit=AsyncMock())
    service = _service(
        repo,
        _reader(mode=PatrolRemediationMode.DISABLED),
        evaluation=evaluation,
        admission=admission,
    )

    with pytest.raises(BadRequestError) as raised:
        await _propose(service, repo)

    assert raised.value.error_key == "apiErrors.patrolRemediation.disabled"
    evaluation.evaluate_remediation.assert_not_awaited()
    admission.admit.assert_not_awaited()
    assert repo.remediations == {}


@pytest.mark.asyncio
async def test_propose_without_an_evaluator_is_denied_policy_unavailable():
    repo = Repo()
    admission = SimpleNamespace(admit=AsyncMock())
    service = _service(repo, _reader(), evaluation=None, admission=admission)

    with pytest.raises(ConflictError) as raised:
        await _propose(service, repo)

    assert raised.value.error_key == "apiErrors.patrolRemediation.policyDenied"
    assert "POLICY_UNAVAILABLE" in str(raised.value)
    admission.admit.assert_not_awaited()
    assert repo.remediations == {}


@pytest.mark.asyncio
async def test_propose_with_an_unavailable_published_revision_is_denied():
    repo = Repo()
    admission = SimpleNamespace(admit=AsyncMock())
    service = _service(repo, _reader(cedar=MISSING_REVISION), admission=admission)

    with pytest.raises(ConflictError) as raised:
        await _propose(service, repo)

    assert "POLICY_UNAVAILABLE" in str(raised.value)
    admission.admit.assert_not_awaited()
    assert repo.remediations == {}


@pytest.mark.asyncio
async def test_propose_with_an_unreadable_execution_policy_is_denied():
    repo = Repo()
    reader = _reader()
    admission = SimpleNamespace(admit=AsyncMock())
    service = _service(repo, reader, admission=admission)

    async def broken(**_kwargs):
        raise RuntimePolicyUnavailableError("no head")

    reader.active_execution = broken
    with pytest.raises(ConflictError) as raised:
        await _propose(service, repo)
    assert "POLICY_UNAVAILABLE" in str(raised.value)
    admission.admit.assert_not_awaited()


@pytest.mark.asyncio
async def test_kill_switch_on_the_patrol_execution_run_stops_propose():
    repo = Repo()
    admission = SimpleNamespace(admit=AsyncMock())
    service = _service(repo, _reader(run_ids=[repo.run.execution_run_id]), admission=admission)

    with pytest.raises(ConflictError) as raised:
        await _propose(service, repo)

    assert "KILL_SWITCH" in str(raised.value)
    admission.admit.assert_not_awaited()
    assert repo.remediations == {}


@pytest.mark.asyncio
async def test_kill_switch_on_the_patrol_run_row_does_not_stop_propose():
    repo = Repo()
    service = _service(repo, _reader(run_ids=[UUID(repo.run.id)]))
    remediation = await _propose(service, repo)
    assert remediation.policy_tier == RiskTier.T1


# --------------------------------------------------------------------------- planner


def test_planner_routes_by_tier():
    def decision(outcome: str, tier: str) -> dict:
        return {
            "outcome": outcome,
            "tier": tier,
            "reason": None,
            "matched_policy_ids": [],
            "policy_revision_digest": "sha256:" + "1" * 64,
            "policy_input_digest": "sha256:" + "2" * 64,
            "self_approval_permitted": False,
        }

    assert _plan({"policy_decision": decision("allow", "T0")}).command_type == "RequestActivity"
    approval = _plan({"policy_decision": decision("require_approval", "T2")})
    assert (approval.command_type, approval.payload["tier"]) == ("RequestApproval", "T2")
    # T3 is never offered for approval; the Activity denies it before any send.
    assert _plan({"policy_decision": decision("deny", "T3")}).command_type == "RequestActivity"


# --------------------------------------------------------------------------- send time


EXECUTION_RUN = UUID("60000000-0000-0000-0000-000000000001")
PATROL_EXECUTION_RUN = UUID("60000000-0000-0000-0000-000000000002")


def _stored_remediation(action=PatrolRemediationAction.RESTART_WORKLOAD) -> PatrolRemediation:
    remediation = PatrolRemediation(
        id=str(uuid4()),
        pack_id="pack",
        run_id=str(UUID(int=5)),
        finding_id="finding",
        check_result_id="check",
        fingerprint="f" * 64,
        session_id="session-1",
        action=action,
        target_namespace="opencitadel",
        target_workload="api",
        params_hash="a" * 64,
        idempotency_key="pending",
        created_by="user-1",
        actuator_capability_hash="c" * 64,
        actuator_target_uid="uid-api-1",
        actuator_target_ref="opencitadel-local",
    )
    remediation.idempotency_key = f"rem:{remediation.id}"
    remediation.actuator_operation_id = remediation.id
    remediation.actuator_payload_digest = patrol_actuator_payload_digest(remediation)
    return remediation


class _Objects:
    def __init__(self, payload: dict) -> None:
        self.payload = payload

    async def load_input(self, *, key: str, expected_digest: str) -> dict:
        return self.payload

    async def put_result(self, activity_id: UUID, payload: dict, **_ownership) -> str:
        return "result://remediation"


def _context(tiers: str = "baseline", cedar: str | None = None) -> ActivityContext:
    return ActivityContext(
        worker_id="worker-1",
        claim_generation=1,
        idempotency_key="activity-1",
        owner_user_id="user-1",
        team_id=None,
        run=run_execution_context_for(
            "remediation", run_id=EXECUTION_RUN, policy=_execution(tiers, cedar)
        ),
    )


_REQUEST = ActivityRequest(
    activity_id=UUID("70000000-0000-0000-0000-000000000009"),
    activity_type="remediation.execute",
    aggregate_type="run",
    aggregate_id=str(EXECUTION_RUN),
    generation=0,
    timeout_at=datetime(2026, 8, 26, tzinfo=UTC),
    input_ref="input://remediation",
    input_digest="a" * 64,
)


async def _recorded(remediation, tiers: str = "baseline") -> PolicyDecision:
    reader = _reader(tiers)
    snapshot = derive_run_policy_snapshot(reader.execution, RunFamily.REMEDIATION)
    return await _evaluation(reader).evaluate_remediation(
        remediation=remediation,
        snapshot=snapshot,
        finding_level="critical",
        execution_run_id=PATROL_EXECUTION_RUN,
        # The send-time inputs: the Run's (personal) workspace and the proposer.
        scope=SCOPE,
        requester_user_id=remediation.created_by,
    )


async def _send(
    *,
    recorded_tiers: str = "baseline",
    run_tiers: str = "baseline",
    run_cedar: str | None = None,
    reader: MutablePolicyReader | None = None,
    evaluation="default",
    action=PatrolRemediationAction.RESTART_WORKLOAD,
    payload_update: dict | None = None,
    stored_update: dict | None = None,
    effects=None,
    request_payload: dict | None = None,
):
    remediation = _stored_remediation(action)
    recorded = await _recorded(remediation, recorded_tiers)
    remediation.policy_tier = recorded.tier
    remediation.policy_revision_digest = recorded.policy_revision_digest
    for key, value in (stored_update or {}).items():
        setattr(remediation, key, value)
    payload = {
        "remediation_id": remediation.id,
        "session_id": "session-1",
        "policy_decision": recorded.model_dump(mode="json"),
        "finding_level": "critical",
        "patrol_execution_run_id": str(PATROL_EXECUTION_RUN),
        **(payload_update or {}),
    }
    reader = reader or _reader(run_tiers)
    executor = AsyncMock()
    executor.get.return_value = remediation
    executor.execute.return_value = {"status": "executed"}
    handler = RemediationActivityHandler(
        objects=_Objects({k: v for k, v in payload.items() if v is not None}),
        executor=executor,
        policy_reader=reader,
        policy_evaluation=_evaluation(reader) if evaluation == "default" else evaluation,
        effects=effects,
    )
    request = _REQUEST.model_copy(update={"input_payload": request_payload or {}})
    outcome = await handler.execute(request, _context(run_tiers, run_cedar))
    return outcome, executor


@pytest.mark.asyncio
async def test_remediation_send_recomputes_and_policy_drift_blocks():
    # Approved as T1 under the baseline; the Run's frozen governance says template (T2).
    outcome, executor = await _send(
        recorded_tiers="baseline",
        run_tiers="template",
        action=PatrolRemediationAction.ROLLBACK_WORKLOAD,
    )
    assert (outcome.status, outcome.failure_code) == ("failed", "POLICY_DRIFT")
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_with_a_matching_verdict_executes_once():
    outcome, executor = await _send()
    assert outcome.status == "succeeded"
    executor.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_input_digest_mismatch_is_policy_drift():
    # The target identity changed after the verdict was recorded.
    outcome, executor = await _send(stored_update={"actuator_target_uid": "uid-other"})
    assert (outcome.status, outcome.failure_code) == ("failed", "POLICY_DRIFT")
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_stored_tier_differing_from_the_run_input_is_policy_drift():
    outcome, executor = await _send(stored_update={"policy_tier": RiskTier.T0})
    assert (outcome.status, outcome.failure_code) == ("failed", "POLICY_DRIFT")
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_without_an_evaluator_is_policy_unavailable():
    outcome, executor = await _send(evaluation=None)
    assert (outcome.status, outcome.failure_code) == ("failed", "POLICY_DENIED")
    assert outcome.public_data == {"status": "not_sent", "reason": "POLICY_UNAVAILABLE"}
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_with_an_unavailable_revision_is_policy_unavailable():
    outcome, executor = await _send(run_cedar=MISSING_REVISION)
    assert outcome.public_data == {"status": "not_sent", "reason": "POLICY_UNAVAILABLE"}
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_of_a_t3_verdict_is_denied_without_approval():
    denied = PolicyDecision(
        outcome="deny",
        tier=RiskTier.T3,
        reason="POLICY_DENIED",
        matched_policy_ids=(),
        policy_revision_digest="sha256:" + "1" * 64,
        policy_input_digest="sha256:" + "2" * 64,
        self_approval_permitted=False,
    )
    current = AsyncMock(return_value=denied)
    evaluation = SimpleNamespace(evaluate_remediation=current)
    outcome, executor = await _send(
        evaluation=evaluation,
        payload_update={"policy_decision": denied.model_dump(mode="json")},
        stored_update={
            "policy_tier": RiskTier.T3,
            "policy_revision_digest": denied.policy_revision_digest,
        },
    )
    assert (outcome.status, outcome.failure_code) == ("failed", "POLICY_DENIED")
    assert outcome.public_data == {"status": "not_sent", "reason": "POLICY_DENIED"}
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("killed", [EXECUTION_RUN, PATROL_EXECUTION_RUN])
async def test_kill_switch_on_either_execution_run_stops_send(killed):
    outcome, executor = await _send(reader=_reader(run_ids=[killed]))
    assert (outcome.status, outcome.failure_code) == ("failed", "POLICY_DENIED")
    assert outcome.public_data == {"status": "not_sent", "reason": "KILL_SWITCH"}
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_kill_switch_on_the_patrol_run_row_does_not_stop_send():
    outcome, executor = await _send(reader=_reader(run_ids=[UUID(int=5)]))
    assert outcome.status == "succeeded"
    executor.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_pre_change_proposal_keeps_its_approved_send():
    # Proposed before this change: no verdict in the Run input or the row.
    outcome, executor = await _send(
        payload_update={
            "policy_decision": None,
            "finding_level": None,
            "patrol_execution_run_id": None,
        },
        stored_update={"policy_tier": None, "policy_revision_digest": None},
    )
    assert outcome.status == "succeeded"
    executor.execute.assert_awaited_once()


class _Effects:
    """Effect journal stand-in: ``journal_state`` None means no operation yet."""

    def __init__(self, journal_state: str | None = None) -> None:
        self.journal_state = journal_state
        self.invoked = []
        self.store = self

    async def get(self, *, operation_id, run_id, scope):
        if self.journal_state is None:
            raise NotFoundError("no effect operation")
        return {"body": {"state": self.journal_state}}

    async def invoke(self, spec, context, send, *, interpret):
        # Recovery of a dispatched operation queries the journal; never re-sends.
        self.invoked.append(spec)
        return SimpleNamespace(state="applied", result={"status": "executed"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "denial",
    [
        {"evaluation": None},
        {"reader": "kill"},
        {"stored_update": {"policy_tier": RiskTier.T0}},
    ],
    ids=["unavailable", "kill_switch", "drift"],
)
async def test_dispatched_operation_recovers_through_the_journal_despite_a_denial(denial):
    effects = _Effects(journal_state="sending")
    kwargs = dict(denial)
    if kwargs.get("reader") == "kill":
        kwargs["reader"] = _reader(run_ids=[EXECUTION_RUN])
    outcome, _ = await _send(effects=effects, **kwargs)
    assert outcome.status == "succeeded"
    assert outcome.public_data.get("status") != "not_sent"
    assert len(effects.invoked) == 1


@pytest.mark.asyncio
async def test_prepared_operation_is_still_denied_before_its_first_send():
    effects = _Effects(journal_state="prepared")
    outcome, _ = await _send(effects=effects, evaluation=None)
    assert outcome.public_data == {"status": "not_sent", "reason": "POLICY_UNAVAILABLE"}
    assert effects.invoked == []


@pytest.mark.asyncio
async def test_claimed_send_resolves_instead_of_denying():
    # The proposal was claimed (EXECUTING) by an earlier attempt: execute() resolves it.
    outcome, executor = await _send(
        evaluation=None, stored_update={"status": PatrolRemediationStatus.EXECUTING}
    )
    assert outcome.status == "succeeded"
    executor.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_malformed_run_verdict_is_policy_unavailable():
    outcome, executor = await _send(payload_update={"policy_decision": {"outcome": "allow"}})
    assert outcome.public_data == {"status": "not_sent", "reason": "POLICY_UNAVAILABLE"}
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_malformed_planner_verdict_fails_closed_through_the_activity():
    command = _plan({"policy_decision": {"outcome": "require_approval", "tier": "T9"}})
    assert command.command_type == "RequestActivity"
    assert command.payload["input_payload"] == {"policy_unavailable": "POLICY_UNAVAILABLE"}
    outcome, executor = await _send(request_payload=command.payload["input_payload"])
    assert outcome.public_data == {"status": "not_sent", "reason": "POLICY_UNAVAILABLE"}
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_rollback_effect_operation_spec_is_unchanged_by_evaluation():
    effects = _Effects()
    outcome, executor = await _send(
        action=PatrolRemediationAction.ROLLBACK_WORKLOAD, effects=effects
    )
    captured = effects.invoked
    assert outcome.status == "succeeded"
    (spec,) = captured
    remediation = executor.get.return_value
    assert spec.capability == "dedupe_resolve"
    assert spec.provider_identity == "ops-actuator"
    assert spec.provider_locator == {
        "remediation_id": remediation.id,
        "action": "rollback_workload",
    }
    assert spec.arguments_digest == remediation.actuator_payload_digest
    assert spec.contract_digest == remediation.actuator_capability_hash
    executor.get.assert_awaited_once()


# --------------------------------------------------------------------------- persistence


def test_proposals_without_policy_fields_still_load_and_new_fields_round_trip():
    legacy = _stored_remediation().model_dump(mode="json")
    legacy.pop("policy_tier")
    legacy.pop("policy_revision_digest")
    loaded = PatrolRemediation.model_validate(legacy)
    assert (loaded.policy_tier, loaded.policy_revision_digest) == (None, None)
    assert PatrolRemediationModel.from_domain(loaded).to_domain() == loaded

    governed = _stored_remediation()
    governed.policy_tier = RiskTier.T2
    governed.policy_revision_digest = "sha256:" + "3" * 64
    assert PatrolRemediationModel.from_domain(governed).to_domain() == governed
