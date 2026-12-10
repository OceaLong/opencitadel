"""P4-A06 at the decide paths: quorum votes, duplicate approvers, lost standing.

The real ``AgentService`` single/batch decisions run through
``ApprovalDecisionGate`` with the in-memory unit of work of the eligibility
tests. The earlier votes of a T2 come from the event stream / command inbox
read (``approval_quorum``), never from the approval projection: every vote is
checked for eligibility (``QUORUM_DUPLICATE_APPROVER`` against those votes)
and re-checks every earlier voter -- team standing, account status and global
role -- under the same approver lock; the ones no longer eligible travel with
the vote as ``revoked_approvers`` and the Run drops exactly those. A personal
workspace can never reach a T2 quorum, so policy evaluation denies it with
``QUORUM_UNSATISFIABLE`` before any approval is requested, for tool calls and
remediations alike.
"""

from __future__ import annotations

from dataclasses import replace
from uuid import UUID

import pytest

from app.application.execution.policy_evaluation import PolicyEvaluationService
from app.application.services.agent_service import BatchDecisionInput
from app.application.services.approver_eligibility import ApproverStanding
from app.domain.errors import ApprovalForbidden
from app.domain.models.patrol import PatrolRemediation
from app.domain.models.scope import OwnerScope
from app.domain.models.team import TeamRole
from app.domain.models.tool_policy import ToolEffect
from app.domain.repositories.execution_usage_repository import QuorumVoter
from app.domain.runtime_policy import ExecutionPolicy
from app.domain.runtime_policy.execution import GovernanceExecutionPolicy
from app.domain.services.policy.model import QUORUM_UNSATISFIABLE, RiskTier
from tests.app.application.execution.test_policy_evaluation import (
    SHELL_POLICY,
    _contract,
    _Revisions,
)
from tests.app.application.services.test_approver_eligibility import (
    REQUESTER,
    TEAM,
    Directory,
    _decide_harness,
    _entry,
    _principal,
)
from tests.app.execution_test_support import run_execution_context_for

ADMIN = ApproverStanding(team_role=TeamRole.ADMIN, group_member=False)
GROUP = ApproverStanding(team_role=TeamRole.MEMBER, group_member=True)
LEFT_GROUP = ApproverStanding(team_role=TeamRole.MEMBER, group_member=False)


def _voter(user_id: str, *, role: str = "user", status: str = "active") -> QuorumVoter:
    return QuorumVoter(user_id=user_id, global_role=role, status=status)


def _t2(*, projected: tuple[str, ...] = (), **kwargs):
    # ``projected``: what the (possibly lagging) approval projection shows.
    return replace(
        _entry(tier="T2", self_approval_permitted=False, **kwargs),
        quorum_required=2,
        quorum_approvers=projected,
    )


def _sent(uow):
    return uow.execution_commands.receive.call_args.args[0]


async def _decide(agent, entry, actor: str, decision: str = "approved"):
    return await agent.decide_approval(
        approval_id=entry.approval_id,
        owner_scope=OwnerScope.team(actor, TEAM),
        decision=decision,
        principal=_principal(actor),
    )


async def test_first_vote_is_submitted_as_a_quorum_vote():
    entry = _t2()
    _, agent, uow, _ = _decide_harness(Directory(**{"admin-a": ADMIN}), entries=[entry])
    await _decide(agent, entry, "admin-a")
    sent = _sent(uow)
    assert (sent.command_type, sent.command_schema_version) == ("DecideApproval", 4)
    assert list(sent.payload["revoked_approvers"]) == []
    uow.execution_usage.approval_quorum.assert_awaited_once()
    # The progress vote is audited with its quorum position (P4-A08).
    log = uow.approval_audit.append.call_args.kwargs["log"]
    assert log.action == "agent_approval_approved"
    assert log.metadata["tier"] == "T2"
    assert log.metadata["quorum"] == {"position": 1, "required": 2}


async def test_second_vote_before_the_first_is_projected_still_completes_the_quorum():
    # The projection has not caught up (no votes shown); the event stream has
    # admin-a's vote. It is re-checked and kept: nothing is revoked, so the
    # Run counts admin-a + admin-b = 2 (domain: ApprovalDecided).
    directory = Directory(**{"admin-a": ADMIN, "admin-b": GROUP})
    entry = _t2(projected=())
    _, agent, uow, _ = _decide_harness(
        directory, entries=[entry], voters={entry.approval_id: (_voter("admin-a"),)}
    )
    await _decide(agent, entry, "admin-b")
    assert list(_sent(uow).payload["revoked_approvers"]) == []
    # The earlier voter's standing is read after the shared lock, before the command.
    assert directory.journal == [
        "begin",
        f"lock:{TEAM}:shared",
        "requester",
        f"standing:{TEAM}:admin-b",
        f"standing:{TEAM}:admin-a",
        "command",
        "audit",
        "commit",
    ]
    # The vote that reaches the quorum: position 2 of 2.
    log = uow.approval_audit.append.call_args.kwargs["log"]
    assert log.metadata["quorum"] == {"position": 2, "required": 2}


async def test_votes_of_distinct_approvers_are_distinct_commands():
    # The inbox deduplicates by command id: a second approver's "approved"
    # must not collapse into the first approver's command.
    directory = Directory(**{"admin-a": ADMIN, "admin-b": ADMIN})
    entry = _t2()
    _, agent, uow, _ = _decide_harness(directory, entries=[entry])
    await _decide(agent, entry, "admin-a")
    first_id = _sent(uow).command_id
    _, agent, uow, _ = _decide_harness(
        directory, entries=[entry], voters={entry.approval_id: (_voter("admin-a"),)}
    )
    await _decide(agent, entry, "admin-b")
    assert _sent(uow).command_id != first_id


async def test_same_approver_twice_is_403_quorum_duplicate_approver():
    # Also when the earlier vote is only in the event stream / inbox so far.
    entry = _t2(projected=())
    _, agent, uow, _ = _decide_harness(
        Directory(**{"admin-a": ADMIN}),
        entries=[entry],
        voters={entry.approval_id: (_voter("admin-a"),)},
    )
    with pytest.raises(ApprovalForbidden) as raised:
        await _decide(agent, entry, "admin-a")
    assert raised.value.eligibility_code == "QUORUM_DUPLICATE_APPROVER"
    uow.execution_commands.receive.assert_not_called()


async def test_prior_approver_may_still_reject():
    entry = _t2()
    _, agent, uow, _ = _decide_harness(
        Directory(**{"admin-a": ADMIN}),
        entries=[entry],
        voters={entry.approval_id: (_voter("admin-a"),)},
    )
    await _decide(agent, entry, "admin-a", "rejected")
    assert _sent(uow).payload["decision"] == "rejected"
    # A rejection is never a quorum vote: no earlier votes are read.
    uow.execution_usage.approval_quorum.assert_not_awaited()


async def test_first_voter_who_left_the_approver_group_is_revoked():
    directory = Directory(**{"admin-a": LEFT_GROUP, "admin-b": ADMIN})
    entry = _t2()
    _, agent, uow, _ = _decide_harness(
        directory, entries=[entry], voters={entry.approval_id: (_voter("admin-a"),)}
    )
    await _decide(agent, entry, "admin-b")
    # The Run drops the revoked vote and keeps waiting (domain test).
    assert list(_sent(uow).payload["revoked_approvers"]) == ["admin-a"]


@pytest.mark.parametrize(
    "voter",
    [
        _voter("admin-a", role="auditor"),
        _voter("admin-a", status="disabled"),
        QuorumVoter(user_id="admin-a", global_role=None, status=None),  # deleted
    ],
    ids=["became_auditor", "disabled", "deleted"],
)
async def test_first_voter_who_became_auditor_or_was_disabled_is_revoked(voter):
    # Still an ADMIN of the team on paper; the account itself no longer stands.
    directory = Directory(**{"admin-a": ADMIN, "admin-b": ADMIN})
    entry = _t2()
    _, agent, uow, _ = _decide_harness(
        directory, entries=[entry], voters={entry.approval_id: (voter,)}
    )
    await _decide(agent, entry, "admin-b")
    assert list(_sent(uow).payload["revoked_approvers"]) == ["admin-a"]


async def test_t1_vote_is_unchanged_single_approval():
    entry = _entry(tier="T1")
    directory = Directory(**{"admin-a": ADMIN})
    _, agent, uow, _ = _decide_harness(directory, entries=[entry])
    await _decide(agent, entry, "admin-a")
    sent = _sent(uow)
    assert list(sent.payload["revoked_approvers"]) == []
    assert sent.command_id.version == 5
    uow.execution_usage.approval_quorum.assert_not_awaited()
    assert directory.journal.count(f"standing:{TEAM}:admin-a") == 1


async def test_every_batch_item_votes_with_its_own_quorum():
    batch_id, run_id = UUID(int=77), UUID(int=78)
    t1 = _entry(batch_id=batch_id, run_id=run_id, tier="T1")
    t2 = _t2(batch_id=batch_id, run_id=run_id)
    directory = Directory(**{"admin-a": LEFT_GROUP, "admin-c": ADMIN, "admin-b": ADMIN})
    _, agent, uow, _ = _decide_harness(
        directory,
        entries=[t1, t2],
        voters={t2.approval_id: (_voter("admin-a"), _voter("admin-c"))},
    )
    outcome = await agent.decide_approval_batch(
        batch_id=batch_id,
        owner_scope=OwnerScope.team("admin-b", TEAM),
        decisions=[
            BatchDecisionInput(item.invocation_id, item.subject_digest, "approved")
            for item in (t1, t2)
        ],
        principal=_principal("admin-b"),
    )
    assert [result.status for result in outcome.results] == ["applied", "applied"]
    sent = _sent(uow)
    assert (sent.command_type, sent.command_schema_version) == ("DecideApprovalBatch", 2)
    revoked = {
        item["approval_id"]: list(item["revoked_approvers"]) for item in sent.payload["decisions"]
    }
    assert revoked == {str(t1.approval_id): [], str(t2.approval_id): ["admin-a"]}


async def test_batch_duplicate_approver_refuses_the_whole_batch():
    batch_id, run_id = UUID(int=79), UUID(int=80)
    t1 = _entry(batch_id=batch_id, run_id=run_id, tier="T1")
    t2 = _t2(batch_id=batch_id, run_id=run_id)
    _, agent, uow, _ = _decide_harness(
        Directory(**{"admin-a": ADMIN}),
        entries=[t1, t2],
        voters={t2.approval_id: (_voter("admin-a"),)},
    )
    with pytest.raises(ApprovalForbidden) as raised:
        await agent.decide_approval_batch(
            batch_id=batch_id,
            owner_scope=OwnerScope.team("admin-a", TEAM),
            decisions=[
                BatchDecisionInput(item.invocation_id, item.subject_digest, "approved")
                for item in (t1, t2)
            ],
            principal=_principal("admin-a"),
        )
    assert raised.value.eligibility_code == "QUORUM_DUPLICATE_APPROVER"
    uow.execution_commands.receive.assert_not_called()


async def test_requester_cannot_be_one_of_the_t2_approvers():
    entry = _t2()
    directory = Directory(**{"admin-a": ADMIN, REQUESTER: ADMIN})
    _, agent, _, _ = _decide_harness(
        directory, entries=[entry], voters={entry.approval_id: (_voter("admin-a"),)}
    )
    with pytest.raises(ApprovalForbidden) as raised:
        await _decide(agent, entry, REQUESTER)
    assert raised.value.eligibility_code == "SELF_APPROVAL_FORBIDDEN"


# ---------------------------------------------------------------------------
# Evaluation: personal T2 is denied before RequestApproval
# ---------------------------------------------------------------------------


def _context(*, team_id: str | None):
    from app.domain.execution.activity import ActivityContext

    policy = ExecutionPolicy(governance=GovernanceExecutionPolicy(tiers="template"))
    run = run_execution_context_for(
        "agent",
        owner_user_id=None if team_id else "user-1",
        team_id=team_id,
        policy=policy,
    )
    return ActivityContext(
        worker_id="worker",
        claim_generation=1,
        idempotency_key="claim",
        owner_user_id=None if team_id else "user-1",
        team_id=team_id,
        run=run,
    )


def _irreversible():
    return _contract(
        "drop_database",
        SHELL_POLICY.model_copy(update={"effect": ToolEffect.IRREVERSIBLE}),
    )


async def test_personal_scope_t2_denied_quorum_unsatisfiable():
    service = PolicyEvaluationService(cedar_revisions=_Revisions())
    team = await service.evaluate_tool(
        subject=None,  # type: ignore[arg-type]
        contract=_irreversible(),
        arguments={},
        context=_context(team_id=TEAM),
    )
    assert (team.outcome, team.tier) == ("require_approval", RiskTier.T2)

    personal = await service.evaluate_tool(
        subject=None,  # type: ignore[arg-type]
        contract=_irreversible(),
        arguments={},
        context=_context(team_id=None),
    )
    assert (personal.outcome, personal.tier, personal.reason) == (
        "deny",
        RiskTier.T3,
        QUORUM_UNSATISFIABLE,
    )
    # Same policy revision and input: only the quorum floor turned it to deny.
    assert personal.matched_policy_ids == team.matched_policy_ids
    assert personal.self_approval_permitted is False


def _rollback() -> PatrolRemediation:
    return PatrolRemediation(
        pack_id="pack",
        run_id=str(UUID(int=5)),
        finding_id="f",
        check_result_id="c",
        fingerprint="fp",
        action="rollback_workload",
        target_namespace="prod",
        target_workload="api",
        params_hash="h",
        idempotency_key="k",
        created_by="proposer",
    )


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        (OwnerScope.team("proposer", TEAM), ("require_approval", RiskTier.T2, None)),
        (OwnerScope.personal("proposer"), ("deny", RiskTier.T3, QUORUM_UNSATISFIABLE)),
    ],
)
async def test_remediation_is_evaluated_with_the_proposal_scope_and_requester(scope, expected):
    service = PolicyEvaluationService(cedar_revisions=_Revisions())
    snapshot = _context(team_id=TEAM).run.policy_snapshot
    decision = await service.evaluate_remediation(
        remediation=_rollback(),
        snapshot=snapshot,
        finding_level="critical",
        execution_run_id=None,
        scope=scope,
        requester_user_id="proposer",
    )
    assert (decision.outcome, decision.tier, decision.reason) == expected


async def test_baseline_never_produces_t2_so_personal_scope_is_unchanged():
    service = PolicyEvaluationService(cedar_revisions=_Revisions())
    policy = ExecutionPolicy()
    run = run_execution_context_for("agent", policy=policy)
    from app.domain.execution.activity import ActivityContext

    context = ActivityContext(
        worker_id="worker",
        claim_generation=1,
        idempotency_key="claim",
        owner_user_id="user-1",
        team_id=None,
        run=run,
    )
    decision = await service.evaluate_tool(
        subject=None,  # type: ignore[arg-type]
        contract=_irreversible(),
        arguments={},
        context=context,
    )
    assert (decision.outcome, decision.tier) == ("require_approval", RiskTier.T1)


# ---------------------------------------------------------------------------
# A T2 remediation approval end to end: AgentService -> Run aggregate
# ---------------------------------------------------------------------------


async def test_t2_remediation_approval_needs_two_distinct_votes_through_decide_approval():
    from app.domain.execution.run import RunFamily, RunStatus
    from tests.app.domain.execution.test_approval_quorum import (
        INPUT as POLICY_INPUT,
    )
    from tests.app.domain.execution.test_approval_quorum import (
        REVISION,
        Run,
        _approval_id,
        _command,
    )

    # The patrol planner's remediation approval: no tool subject, frozen T2.
    run = Run(family=RunFamily.REMEDIATION)
    run.apply(
        _command(
            "RequestApproval",
            {
                "approval_id": str(_approval_id(0)),
                "subject_activity_id": str(UUID(int=601)),
                "approval_kind": "tool_effect",
                "risk_summary": "Roll Deployment/api in prod back to the previous revision.",
                "subject_label": "rollback_workload",
                "tier": "T2",
                "policy_revision_digest": REVISION,
                "policy_input_digest": POLICY_INPUT,
            },
            version=3,
        )
    )
    assert run.state.pending_approvals[0].required_approvals == 2
    entry = replace(
        _entry(tier="T2", self_approval_permitted=False, approval_kind="tool_effect"),
        approval_id=_approval_id(0),
        subject_digest=None,
        quorum_required=2,
    )
    directory = Directory(**{"admin-a": ADMIN, "admin-b": ADMIN})

    async def vote(actor: str) -> list[str]:
        # Earlier votes as the event stream holds them (the Run's approval_quorum).
        stream = tuple(_voter(user) for _, user in run.state.approval_quorum)
        _, agent, uow, _ = _decide_harness(
            directory, entries=[entry], voters={entry.approval_id: stream}
        )
        uow.execution_usage.approval_subject.return_value = None
        await _decide(agent, entry, actor)
        sent = _sent(uow)
        return run.apply(
            _command(sent.command_type, dict(sent.payload), version=sent.command_schema_version)
        )

    assert await vote("admin-a") == ["ApprovalQuorumProgress"]
    assert (run.state.status, run.state.wait_reason) == (RunStatus.WAITING, "approval")
    # The same admin again is refused before any command is written.
    with pytest.raises(ApprovalForbidden) as raised:
        await vote("admin-a")
    assert raised.value.eligibility_code == "QUORUM_DUPLICATE_APPROVER"
    assert await vote("admin-b") == ["ApprovalDecided", "RunResumed"]
    assert run.state.approval_decisions == ((_approval_id(0), "approved", ""),)
