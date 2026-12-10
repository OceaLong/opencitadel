"""P4-A05: who may decide an approval (approver groups, no self-approval).

The rule tests drive ``ApproverEligibilityService.check`` directly; the decide
path tests drive the real ``AgentService`` single/batch decisions through
``ApprovalDecisionGate`` with an in-memory unit of work, asserting that the
eligibility read happens under the approver lock of the same unit of work
that writes the decision command.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.application.execution.command_ingress import CommandIngress
from app.application.ports.queries import ApprovalInboxEntry
from app.application.services.agent_service import AgentService, BatchDecisionInput
from app.application.services.approver_eligibility import (
    ApprovalDecisionGate,
    ApproverEligibilityService,
    ApproverStanding,
)
from app.domain.errors import ApprovalForbidden, ForbiddenError
from app.domain.models.scope import OwnerScope, Principal
from app.domain.models.team import TeamRole
from app.domain.models.user import GlobalRole
from app.domain.runtime_policy.execution import GovernanceExecutionPolicy
from app.domain.services.policy.model import RiskTier

TEAM = "team-a"
REQUESTER = "requester"
# Eligibility restrictions apply under the recommended template tiers; the
# baseline keeps the pre-upgrade behaviour (spec §4.4, P4-A01).
TEMPLATE = GovernanceExecutionPolicy(tiers="template")
BASELINE = GovernanceExecutionPolicy()
MEMBER = ApproverStanding(team_role=TeamRole.MEMBER, group_member=False)


class Directory:
    """Approver standings by user; records every read for ordering checks."""

    def __init__(self, journal: list[str] | None = None, **standings: ApproverStanding):
        # The requester is a plain team member unless a test says otherwise.
        self.standings = {REQUESTER: MEMBER, **standings}
        self.journal = journal if journal is not None else []

    async def approver_standing(self, team_id: str, user_id: str) -> ApproverStanding:
        self.journal.append(f"standing:{team_id}:{user_id}")
        return self.standings.get(user_id, ApproverStanding(team_role=None, group_member=False))

    async def lock_team_approvers(self, team_id: str, *, exclusive: bool) -> None:
        self.journal.append(f"lock:{team_id}:{'exclusive' if exclusive else 'shared'}")


def _entry(
    *,
    team_id: str | None = TEAM,
    owner_user_id: str | None = None,
    approval_kind: str = "tool_effect",
    tier: str | None = "T1",
    self_approval_permitted: bool | None = False,
    batch_id: UUID | None = None,
    run_id: UUID | None = None,
) -> ApprovalInboxEntry:
    return ApprovalInboxEntry(
        approval_id=uuid4(),
        run_id=run_id or uuid4(),
        source_entity_type="session",
        source_entity_id="session-1",
        approval_kind=approval_kind,
        subject_activity_id=uuid4(),
        subject_label="write_order",
        risk_summary="Write to an external system",
        status="pending",
        decision=None,
        decided_by_user_id=None,
        requested_at=datetime(2026, 12, 1, tzinfo=UTC),
        decided_at=None,
        batch_id=batch_id,
        invocation_id=uuid4(),
        subject_digest="a" * 64,
        team_id=team_id,
        owner_user_id=owner_user_id if team_id is None else None,
        tier=tier,
        self_approval_permitted=self_approval_permitted,
    )


def _principal(user_id: str, *, role: GlobalRole = GlobalRole.USER) -> Principal:
    return Principal(user_id=user_id, global_role=role, team_roles={TEAM: TeamRole.MEMBER})


async def _check(
    *,
    actor: str = REQUESTER,
    directory: Directory | None = None,
    approval: ApprovalInboxEntry | None = None,
    tier: RiskTier | None = RiskTier.T1,
    self_approval_permitted: bool | None = False,
    prior_approvers: tuple[str, ...] = (),
    governance: GovernanceExecutionPolicy | None = None,
    role: GlobalRole = GlobalRole.USER,
):
    service = ApproverEligibilityService(directory or Directory())
    return await service.check(
        actor=_principal(actor, role=role),
        approval=approval or _entry(),
        run_requester_user_id=REQUESTER,
        tier=tier,
        self_approval_permitted=self_approval_permitted,
        prior_approvers=prior_approvers,
        governance=governance or TEMPLATE,
    )


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


async def test_requester_self_approve_t1_team_is_403_self_approval_forbidden():  # P4-A05
    # Even a team OWNER cannot approve the T1 call their own Run requested.
    owner = Directory(**{REQUESTER: ApproverStanding(team_role=TeamRole.OWNER, group_member=True)})
    result = await _check(directory=owner)
    assert (result.eligible, result.code) == (False, "SELF_APPROVAL_FORBIDDEN")

    _, agent, uow, _ = _decide_harness(owner, entries=[_entry()])
    with pytest.raises(ApprovalForbidden) as raised:
        await agent.decide_approval(
            approval_id=uow.entries[0].approval_id,
            owner_scope=OwnerScope.team(REQUESTER, TEAM),
            decision="approved",
            principal=_principal(REQUESTER),
        )
    assert raised.value.status_code == 403
    assert raised.value.eligibility_code == "SELF_APPROVAL_FORBIDDEN"
    uow.execution_commands.receive.assert_not_called()
    uow.commit.assert_not_called()


async def test_requester_self_approve_allowed_when_policy_permits():  # P4-A05 second half
    result = await _check(self_approval_permitted=True)
    assert (result.eligible, result.code) == (True, "OK")
    # The workspace governance switch still overrides a permitting policy.
    denied = await _check(
        self_approval_permitted=True,
        governance=GovernanceExecutionPolicy(tiers="template", self_approval="deny"),
    )
    assert (denied.eligible, denied.code) == (False, "SELF_APPROVAL_FORBIDDEN")


async def test_clarification_always_allows_requester():
    for governance in (
        BASELINE,
        TEMPLATE,
        GovernanceExecutionPolicy(self_approval="deny"),
        GovernanceExecutionPolicy(tiers="template", self_approval="deny"),
    ):
        result = await _check(
            approval=_entry(approval_kind="clarification"),
            self_approval_permitted=False,
            governance=governance,
        )
        assert (result.eligible, result.code) == (True, "OK")


async def test_t2_never_allows_requester():
    team = await _check(tier=RiskTier.T2, self_approval_permitted=True)
    assert (team.eligible, team.code) == (False, "SELF_APPROVAL_FORBIDDEN")
    # Personal workspace: the owner is always the requester, so a personal T2
    # (tool or remediation) can never reach its quorum (Task 10).
    personal = await _check(
        approval=_entry(team_id=None, owner_user_id=REQUESTER, tier="T2"),
        tier=RiskTier.T2,
        self_approval_permitted=True,
    )
    assert (personal.eligible, personal.code) == (False, "QUORUM_UNSATISFIABLE")


async def test_member_not_in_group_not_admin_is_not_eligible():
    directory = Directory(
        member=ApproverStanding(team_role=TeamRole.MEMBER, group_member=False),
        grouped=ApproverStanding(team_role=TeamRole.MEMBER, group_member=True),
        admin=ApproverStanding(team_role=TeamRole.ADMIN, group_member=False),
        owner=ApproverStanding(team_role=TeamRole.OWNER, group_member=False),
        # A group row left behind after the user left the team grants nothing.
        departed=ApproverStanding(team_role=None, group_member=True),
    )
    outcomes = {
        actor: (await _check(actor=actor, directory=directory)).code
        for actor in ("member", "grouped", "admin", "owner", "departed")
    }
    assert outcomes == {
        "member": "APPROVER_NOT_ELIGIBLE",
        "grouped": "OK",
        "admin": "OK",
        "owner": "OK",
        "departed": "APPROVER_NOT_ELIGIBLE",
    }


async def test_personal_workspace_owner_is_eligible_and_others_are_not():
    personal = _entry(team_id=None, owner_user_id=REQUESTER, self_approval_permitted=True)
    assert (await _check(approval=personal, self_approval_permitted=True)).code == "OK"
    stranger = await _check(actor="stranger", approval=personal, self_approval_permitted=True)
    assert stranger.code == "APPROVER_NOT_ELIGIBLE"


async def test_auditor_and_duplicate_approver_are_refused():
    admin = Directory(boss=ApproverStanding(team_role=TeamRole.ADMIN, group_member=True))
    auditor = await _check(actor="boss", directory=admin, role=GlobalRole.AUDITOR)
    assert auditor.code == "AUDITOR_CANNOT_DECIDE"
    duplicate = await _check(actor="boss", directory=admin, prior_approvers=("boss",))
    assert duplicate.code == "QUORUM_DUPLICATE_APPROVER"


async def test_legacy_approval_without_frozen_decision_uses_baseline_rule():
    # Pre-upgrade approvals carry neither tier nor self_approval_permitted:
    # self-approval only in personal scope or for clarifications.
    team = await _check(approval=_entry(tier=None), tier=None, self_approval_permitted=None)
    assert team.code == "SELF_APPROVAL_FORBIDDEN"
    personal = await _check(
        approval=_entry(team_id=None, owner_user_id=REQUESTER, tier=None),
        tier=None,
        self_approval_permitted=None,
    )
    assert personal.code == "OK"
    # A T2 recorded before self_approval_permitted existed is still never self-approvable.
    t2 = await _check(approval=_entry(tier="T2"), tier=RiskTier.T2, self_approval_permitted=None)
    assert t2.code == "SELF_APPROVAL_FORBIDDEN"


# ---------------------------------------------------------------------------
# Decide paths
# ---------------------------------------------------------------------------


def _decide_harness(
    directory: Directory,
    *,
    entries,
    governance=None,
    requester=REQUESTER,
    voters=None,
    service_keys=None,
):
    journal = directory.journal
    run_id = entries[0].run_id

    class Sink:
        def __init__(self):
            self.receive = AsyncMock(side_effect=lambda envelope: journal.append("command"))

    async def run_requester(scope, run):
        journal.append("requester")
        assert run == run_id
        if isinstance(requester, Exception):
            raise requester
        return requester

    uow = SimpleNamespace(
        approver_groups=directory,
        execution_usage=SimpleNamespace(
            approval_subject=AsyncMock(return_value="a" * 64),
            run_requester=AsyncMock(side_effect=run_requester),
            # Earlier T2 votes as the event stream / inbox hold them (Task 10).
            approval_quorum=AsyncMock(
                side_effect=lambda scope, run, approval_id: (voters or {}).get(approval_id, ())
            ),
        ),
        execution_commands=Sink(),
        # The decision's audit outbox entry (P4-A08), same unit of work.
        approval_audit=SimpleNamespace(
            append=AsyncMock(side_effect=lambda **kwargs: journal.append("audit"))
        ),
        commit=AsyncMock(side_effect=lambda: journal.append("commit")),
        entries=entries,
        # Service keys (decision ⑦) by id, as the share-locked re-read sees them.
        service_api_key=SimpleNamespace(
            lock_active_for_decision=AsyncMock(
                side_effect=lambda key_id: (
                    journal.append(f"key:{key_id}") or (service_keys or {}).get(key_id)
                )
            )
        ),
    )

    @asynccontextmanager
    async def factory(auth=None):
        journal.append("begin")
        yield uow

    by_id = {entry.approval_id: entry for entry in entries}
    projection = SimpleNamespace(
        run_id_for_pending_approval=AsyncMock(return_value=run_id),
        pending_approval=AsyncMock(
            side_effect=lambda *, approval_id, owner_scope: by_id.get(approval_id)
        ),
        pending_approvals_for_batch=AsyncMock(
            side_effect=lambda *, batch_id, owner_scope: tuple(
                entry for entry in entries if entry.batch_id == batch_id
            )
        ),
    )
    governance_reads: list[UUID] = []

    async def governance_for_run(run, owner_scope):
        governance_reads.append(run)
        return governance or TEMPLATE

    gate = ApprovalDecisionGate(governance_for_run=governance_for_run)
    agent = AgentService(
        uow_factory=factory,
        admission_service=None,
        command_ingress=CommandIngress(writer=SimpleNamespace(receive=AsyncMock())),
        public_projection=None,
        run_projection=projection,
        approval_gate=gate,
    )
    return gate, agent, uow, governance_reads


async def test_eligibility_is_read_under_the_approver_lock_of_the_decision_transaction():
    directory = Directory(boss=ApproverStanding(team_role=TeamRole.MEMBER, group_member=True))
    entry = _entry()
    _, agent, uow, governance_reads = _decide_harness(directory, entries=[entry])
    await agent.decide_approval(
        approval_id=entry.approval_id,
        owner_scope=OwnerScope.team("boss", TEAM),
        decision="approved",
        principal=_principal("boss"),
    )
    # One transaction: shared approver lock -> standing read -> command -> commit.
    assert directory.journal == [
        "begin",
        f"lock:{TEAM}:shared",
        "requester",
        f"standing:{TEAM}:boss",
        "command",
        "audit",
        "commit",
    ]
    assert governance_reads == [entry.run_id]
    sent = uow.execution_commands.receive.call_args.args[0]
    assert sent.command_type == "DecideApproval"
    assert sent.payload["actor_user_id"] == "boss"


async def test_member_removed_before_the_decision_commits_is_refused():
    # The removal commits first (it holds the exclusive approver lock); the
    # decision's shared lock waits for it and then reads the removed standing.
    directory = Directory(boss=ApproverStanding(team_role=TeamRole.MEMBER, group_member=True))
    original = directory.lock_team_approvers

    async def removal_wins(team_id, *, exclusive):
        await original(team_id, exclusive=exclusive)
        directory.standings["boss"] = ApproverStanding(
            team_role=TeamRole.MEMBER, group_member=False
        )

    directory.lock_team_approvers = removal_wins
    entry = _entry()
    _, agent, uow, _ = _decide_harness(directory, entries=[entry])
    with pytest.raises(ApprovalForbidden) as raised:
        await agent.decide_approval(
            approval_id=entry.approval_id,
            owner_scope=OwnerScope.team("boss", TEAM),
            decision="approved",
            principal=_principal("boss"),
        )
    assert raised.value.eligibility_code == "APPROVER_NOT_ELIGIBLE"
    uow.execution_commands.receive.assert_not_called()


async def test_every_batch_item_is_checked_with_its_own_tier():
    batch_id, run_id = uuid4(), uuid4()
    clarification = _entry(
        batch_id=batch_id, run_id=run_id, approval_kind="clarification", tier="T1"
    )
    critical = _entry(batch_id=batch_id, run_id=run_id, tier="T2", self_approval_permitted=True)
    directory = Directory(
        **{REQUESTER: ApproverStanding(team_role=TeamRole.OWNER, group_member=True)}
    )
    _, agent, uow, _ = _decide_harness(directory, entries=[clarification, critical])
    with pytest.raises(ApprovalForbidden) as raised:
        await agent.decide_approval_batch(
            batch_id=batch_id,
            owner_scope=OwnerScope.team(REQUESTER, TEAM),
            decisions=[
                BatchDecisionInput(item.invocation_id, item.subject_digest, "approved")
                for item in (clarification, critical)
            ],
            principal=_principal(REQUESTER),
        )
    # All-or-nothing like the aggregate: the T2 item refuses the whole batch.
    assert raised.value.eligibility_code == "SELF_APPROVAL_FORBIDDEN"
    uow.execution_commands.receive.assert_not_called()

    # Answering only the clarification item is the requester's own decision.
    outcome = await agent.decide_approval_batch(
        batch_id=batch_id,
        owner_scope=OwnerScope.team(REQUESTER, TEAM),
        decisions=[
            BatchDecisionInput(
                clarification.invocation_id, clarification.subject_digest, "approved"
            )
        ],
        principal=_principal(REQUESTER),
    )
    assert [result.status for result in outcome.results] == ["applied"]
    sent = uow.execution_commands.receive.call_args.args[0]
    assert sent.command_type == "DecideApprovalBatch"
    assert sent.payload["actor_user_id"] == REQUESTER


async def test_personal_t2_remediation_approval_is_refused():
    # A remediation Run's requester is the user who proposed it (the signed
    # physical requester of its admission); in a personal workspace that is
    # always the deciding owner.
    remediation = _entry(
        team_id=None,
        owner_user_id=REQUESTER,
        approval_kind="tool_effect",
        tier="T2",
        self_approval_permitted=True,
    )
    _, agent, uow, _ = _decide_harness(Directory(), entries=[remediation])
    with pytest.raises(ApprovalForbidden) as raised:
        await agent.decide_approval(
            approval_id=remediation.approval_id,
            owner_scope=OwnerScope.personal(REQUESTER),
            decision="approved",
            principal=Principal(user_id=REQUESTER),
        )
    # Task 10 replaced the interim SELF_APPROVAL_FORBIDDEN: a personal T2 can
    # never reach its quorum (policy evaluation already denies new requests).
    assert raised.value.eligibility_code == "QUORUM_UNSATISFIABLE"
    uow.execution_commands.receive.assert_not_called()


async def test_auditor_cannot_decide_and_no_gate_fails_closed():
    entry = _entry()
    _, agent, uow, _ = _decide_harness(Directory(), entries=[entry])
    with pytest.raises(ApprovalForbidden) as raised:
        await agent.decide_approval(
            approval_id=entry.approval_id,
            owner_scope=OwnerScope.team("auditor", TEAM),
            decision="approved",
            principal=_principal("auditor", role=GlobalRole.AUDITOR),
        )
    assert raised.value.eligibility_code == "AUDITOR_CANNOT_DECIDE"
    uow.execution_commands.receive.assert_not_called()

    ungated = AgentService(
        uow_factory=None,
        admission_service=None,
        command_ingress=None,
        public_projection=None,
        run_projection=SimpleNamespace(
            run_id_for_pending_approval=AsyncMock(return_value=entry.run_id),
            pending_approval=AsyncMock(return_value=entry),
        ),
    )
    with pytest.raises(ApprovalForbidden) as unconfigured:
        await ungated.decide_approval(
            approval_id=entry.approval_id,
            owner_scope=OwnerScope.team("boss", TEAM),
            decision="approved",
            principal=_principal("boss"),
        )
    assert unconfigured.value.eligibility_code == "APPROVER_NOT_ELIGIBLE"


# ---------------------------------------------------------------------------
# Baseline governance: behaviour-equivalent to the pre-upgrade platform
# ---------------------------------------------------------------------------


async def test_baseline_team_plain_member_and_requester_can_decide_a_t1():
    directory = Directory(member=MEMBER)
    for actor in ("member", REQUESTER):
        result = await _check(actor=actor, directory=directory, governance=BASELINE)
        assert (actor, result.code) == (actor, "OK")
    # The same approval under the template tiers: neither may.
    assert (await _check(actor="member", directory=directory)).code == "APPROVER_NOT_ELIGIBLE"
    assert (await _check(directory=directory)).code == "SELF_APPROVAL_FORBIDDEN"


@pytest.mark.parametrize("approval_kind", ["tool_effect", "clarification"])
@pytest.mark.parametrize("tier", [None, "T1"])
@pytest.mark.parametrize("scope", ["team", "personal"])
@pytest.mark.parametrize(
    "actor",
    ["requester", "member", "admin", "owner", "grouped", "departed", "auditor", "stranger"],
)
async def test_p4_a01_baseline_eligibility_equals_pre_upgrade_behaviour(
    actor, scope, tier, approval_kind
):
    """Before Phase 4 any non-auditor member of the workspace could decide."""
    directory = Directory(
        member=MEMBER,
        admin=ApproverStanding(team_role=TeamRole.ADMIN, group_member=False),
        owner=ApproverStanding(team_role=TeamRole.OWNER, group_member=False),
        grouped=ApproverStanding(team_role=TeamRole.MEMBER, group_member=True),
        departed=ApproverStanding(team_role=None, group_member=True),
        auditor=MEMBER,
    )
    approval = (
        _entry(tier=tier, approval_kind=approval_kind, self_approval_permitted=None)
        if scope == "team"
        else _entry(
            team_id=None,
            owner_user_id=REQUESTER,
            tier=tier,
            approval_kind=approval_kind,
            self_approval_permitted=None,
        )
    )
    result = await _check(
        actor=actor,
        directory=directory,
        approval=approval,
        tier=RiskTier(tier) if tier else None,
        self_approval_permitted=None,
        governance=BASELINE,
        role=GlobalRole.AUDITOR if actor == "auditor" else GlobalRole.USER,
    )
    workspace_members = (
        {"requester", "member", "admin", "owner", "grouped"} if scope == "team" else {"requester"}
    )
    assert result.eligible is (actor in workspace_members), (actor, result.code)


async def test_removed_requester_cannot_decide_even_a_clarification():
    gone = Directory(**{REQUESTER: ApproverStanding(team_role=None, group_member=False)})
    for governance in (BASELINE, TEMPLATE):
        result = await _check(
            directory=gone,
            approval=_entry(approval_kind="clarification"),
            governance=governance,
        )
        assert result.code == "APPROVER_NOT_ELIGIBLE"


async def test_missing_requester_proof_fails_closed_for_a_new_team_approval():
    directory = Directory(boss=ApproverStanding(team_role=TeamRole.OWNER, group_member=False))
    frozen = _entry(self_approval_permitted=False)
    _, agent, uow, _ = _decide_harness(
        directory, entries=[frozen], requester=LookupError("invocation_requester_proof_required")
    )
    with pytest.raises(ForbiddenError, match="requester proof is missing"):
        await agent.decide_approval(
            approval_id=frozen.approval_id,
            owner_scope=OwnerScope.team("boss", TEAM),
            decision="approved",
            principal=_principal("boss"),
        )
    uow.execution_commands.receive.assert_not_called()

    # A pre-upgrade approval (no frozen decision) of a legacy Run still decides.
    legacy = _entry(tier=None, self_approval_permitted=None)
    _, agent, uow, _ = _decide_harness(
        directory, entries=[legacy], requester=LookupError("invocation_requester_proof_required")
    )
    await agent.decide_approval(
        approval_id=legacy.approval_id,
        owner_scope=OwnerScope.team("boss", TEAM),
        decision="approved",
        principal=_principal("boss"),
    )
    uow.execution_commands.receive.assert_awaited_once()
