"""Decision ⑦: a service key with ``approvals:decide`` may decide T0/T1 approvals only.

The key decides as its own identity ``service_key:<id>`` (command actor and
audit actor) with its owner's standing: it must be bound to the approval's
team (or be its personal owner's unbound key), and a key created by the Run's
requester counts as the requester for the self-approval rules. T2/T3, quorum
approvals, approvals without a frozen tier and clarifications are refused
``APPROVER_NOT_ELIGIBLE`` with a typed ``reason``.
"""

from dataclasses import replace

import pytest

from app.application.services.approver_eligibility import ApproverEligibilityService
from app.domain.errors import ApprovalForbidden
from app.domain.models.scope import OwnerScope, Principal
from app.domain.models.service_api_key import (
    ServiceApiKey,
    ServiceKeyApprover,
    service_key_approver_id,
)
from app.domain.models.team import TeamRole
from app.domain.models.user import GlobalRole
from app.domain.runtime_policy.execution import GovernanceExecutionPolicy
from app.domain.services.policy.model import RiskTier
from tests.app.application.services.test_approver_eligibility import (
    BASELINE,
    REQUESTER,
    TEAM,
    TEMPLATE,
    ApproverStanding,
    Directory,
    _decide_harness,
    _entry,
)

OWNER = "key-owner"
ADMIN = ApproverStanding(team_role=TeamRole.ADMIN, group_member=False)
MEMBER = ApproverStanding(team_role=TeamRole.MEMBER, group_member=False)


def _key(*, owner: str = OWNER, team_id: str | None = TEAM, key_id: str = "k-1"):
    return ServiceKeyApprover(key_id=key_id, owner_user_id=owner, team_id=team_id)


def _record(key: ServiceKeyApprover, *scopes: str, legacy: bool = False) -> ServiceApiKey:
    """The stored key as the share-locked re-read returns it."""
    return ServiceApiKey(
        id=key.key_id,
        owner_user_id=key.owner_user_id,
        name=key.key_id,
        key_hash=f"hash:{key.key_id}",
        prefix="oc_",
        scopes=scopes or ("approvals:decide",),
        team_id=key.team_id,
        legacy_full=legacy,
    )


def _keys(*records: ServiceApiKey) -> dict[str, ServiceApiKey]:
    return {record.id: record for record in records}


def _actor(key: ServiceKeyApprover, role: GlobalRole = GlobalRole.USER) -> Principal:
    return Principal(user_id=service_key_approver_id(key.key_id), global_role=role)


async def _check(
    *,
    key: ServiceKeyApprover | None = None,
    approval=None,
    tier: RiskTier | None = RiskTier.T1,
    governance: GovernanceExecutionPolicy = BASELINE,
    directory: Directory | None = None,
    self_approval_permitted: bool | None = False,
    prior: tuple[str, ...] = (),
    role: GlobalRole = GlobalRole.USER,
):
    key = key or _key()
    approval = approval or _entry(tier=tier.value if tier else None)
    service = ApproverEligibilityService(directory or Directory(**{OWNER: MEMBER}))
    return await service.check(
        actor=_actor(key, role),
        approval=approval,
        run_requester_user_id=REQUESTER,
        tier=tier,
        self_approval_permitted=self_approval_permitted,
        prior_approvers=prior,
        governance=governance,
        service_key=key,
    )


def _outcome(result) -> tuple[str, str | None]:
    return result.code, result.reason


@pytest.mark.parametrize("tier", [RiskTier.T0, RiskTier.T1])
async def test_team_key_decides_t0_and_t1(tier):
    assert _outcome(await _check(tier=tier)) == ("OK", None)


@pytest.mark.parametrize("tier", [RiskTier.T2, RiskTier.T3, None])
async def test_t2_t3_and_untiered_approvals_are_refused_with_a_typed_reason(tier):
    # Owner is a team ADMIN under the template: the refusal is the tier alone.
    directory = Directory(**{OWNER: ADMIN})
    result = await _check(tier=tier, governance=TEMPLATE, directory=directory)
    assert _outcome(result) == ("APPROVER_NOT_ELIGIBLE", "SERVICE_KEY_TIER_NOT_ALLOWED")


async def test_an_approval_needing_several_approvers_is_never_a_keys():
    approval = replace(_entry(tier="T1"), quorum_required=2)
    result = await _check(approval=approval)
    assert _outcome(result) == ("APPROVER_NOT_ELIGIBLE", "SERVICE_KEY_QUORUM_NOT_ALLOWED")


async def test_clarifications_are_not_a_keys_to_answer():
    result = await _check(approval=_entry(approval_kind="clarification"))
    assert _outcome(result) == ("APPROVER_NOT_ELIGIBLE", "SERVICE_KEY_KIND_NOT_ALLOWED")


@pytest.mark.parametrize(
    ("key", "approval"),
    [
        (_key(team_id="team-b"), _entry()),
        (_key(team_id=None), _entry()),
        (_key(team_id=TEAM), _entry(team_id=None, owner_user_id=OWNER)),
        (_key(team_id=None), _entry(team_id=None, owner_user_id="someone-else")),
    ],
    ids=["other-team", "unbound-on-team", "bound-on-personal", "other-personal"],
)
async def test_key_must_be_bound_to_the_approvals_workspace(key, approval):
    result = await _check(key=key, approval=approval)
    assert _outcome(result) == ("APPROVER_NOT_ELIGIBLE", "SERVICE_KEY_SCOPE_MISMATCH")


async def test_personal_owners_unbound_key_decides_their_t1():
    approval = _entry(team_id=None, owner_user_id=OWNER, self_approval_permitted=None)
    result = await _check(key=_key(team_id=None), approval=approval, self_approval_permitted=None)
    assert _outcome(result) == ("OK", None)


async def test_key_created_by_the_requester_counts_as_the_requester():
    requesters_key = _key(owner=REQUESTER)
    directory = Directory(**{REQUESTER: ADMIN})
    # Baseline: the requester may approve their own T1, so may their key.
    assert (await _check(key=requesters_key, directory=directory)).code == "OK"
    # Where the policy forbids self-approval, the key is refused like its owner.
    for governance, permitted in (
        (GovernanceExecutionPolicy(self_approval="deny"), True),
        (TEMPLATE, False),
    ):
        result = await _check(
            key=requesters_key,
            directory=directory,
            governance=governance,
            self_approval_permitted=permitted,
        )
        assert result.code == "SELF_APPROVAL_FORBIDDEN"


async def test_key_never_outranks_its_owner():
    # Template: only OWNER/ADMIN/approver-group members approve; a plain member's key cannot.
    member = await _check(governance=TEMPLATE, directory=Directory(**{OWNER: MEMBER}))
    assert _outcome(member) == ("APPROVER_NOT_ELIGIBLE", "SERVICE_KEY_OWNER_NOT_ELIGIBLE")
    admin = await _check(governance=TEMPLATE, directory=Directory(**{OWNER: ADMIN}))
    assert _outcome(admin) == ("OK", None)
    # An owner who left the team leaves the key with no standing.
    departed = await _check(directory=Directory())
    assert _outcome(departed) == ("APPROVER_NOT_ELIGIBLE", "SERVICE_KEY_OWNER_NOT_ELIGIBLE")


async def test_auditor_owned_key_and_repeat_votes_are_refused():
    auditor = await _check(role=GlobalRole.AUDITOR)
    assert auditor.code == "AUDITOR_CANNOT_DECIDE"
    key = _key()
    for prior in ((service_key_approver_id(key.key_id),), (OWNER,)):
        repeat = await _check(key=key, prior=prior)
        assert repeat.code == "QUORUM_DUPLICATE_APPROVER"


# ---------------------------------------------------------------------------
# Decide path: command and audit name the key
# ---------------------------------------------------------------------------


async def test_t1_decision_records_the_key_as_approver_in_command_and_audit():
    entry = _entry(tier="T1")
    directory = Directory(**{OWNER: MEMBER})
    key = _key()
    _, agent, uow, _ = _decide_harness(
        directory, entries=[entry], governance=BASELINE, service_keys=_keys(_record(key))
    )
    await agent.decide_approval(
        approval_id=entry.approval_id,
        owner_scope=OwnerScope.team(OWNER, TEAM),
        decision="approved",
        principal=_actor(key),
        service_key=key,
    )
    [envelope] = [call.args[0] for call in uow.execution_commands.receive.call_args_list]
    assert envelope.payload["actor_user_id"] == "service_key:k-1"
    audit = uow.approval_audit.append.await_args.kwargs["log"]
    assert audit.actor_user_id == "service_key:k-1"
    assert audit.metadata["approver"] == {
        "type": "service_key",
        "service_key_id": "k-1",
        "owner_user_id": OWNER,
    }
    # The owner's standing was read under the decision's approver lock.
    # The key was re-read after the approver lock, then the owner's standing.
    assert directory.journal[:5] == [
        "begin",
        f"lock:{TEAM}:shared",
        "key:k-1",
        "requester",
        f"standing:{TEAM}:{OWNER}",
    ]


async def test_t2_decision_by_a_key_writes_nothing():
    entry = _entry(tier="T2")
    directory = Directory(**{OWNER: ADMIN})
    key = _key()
    _, agent, uow, _ = _decide_harness(
        directory, entries=[entry], governance=TEMPLATE, service_keys=_keys(_record(key))
    )
    with pytest.raises(ApprovalForbidden) as refused:
        await agent.decide_approval(
            approval_id=entry.approval_id,
            owner_scope=OwnerScope.team(OWNER, TEAM),
            decision="approved",
            principal=_actor(key),
            service_key=key,
        )
    assert refused.value.data == {
        "code": "APPROVER_NOT_ELIGIBLE",
        "reason": "SERVICE_KEY_TIER_NOT_ALLOWED",
    }
    uow.execution_commands.receive.assert_not_called()
    uow.approval_audit.append.assert_not_awaited()


async def test_principal_must_be_the_keys_identity():
    entry = _entry(tier="T1")
    _, agent, uow, _ = _decide_harness(Directory(**{OWNER: MEMBER}), entries=[entry])
    with pytest.raises(ValueError, match="own approver identity"):
        await agent.decide_approval(
            approval_id=entry.approval_id,
            owner_scope=OwnerScope.team(OWNER, TEAM),
            decision="approved",
            principal=Principal(user_id=OWNER),
            service_key=_key(),
        )
    uow.execution_commands.receive.assert_not_called()


@pytest.mark.parametrize(
    ("stored", "reason"),
    [
        (None, "SERVICE_KEY_REVOKED"),
        (_record(_key(), "a2a:invoke", legacy=True), "SERVICE_KEY_SCOPE_MISSING"),
        (_record(_key(team_id="team-b")), "SERVICE_KEY_REVOKED"),
    ],
    ids=["revoked-or-expired", "legacy-full", "rebound"],
)
async def test_key_is_re_read_in_the_deciding_transaction(stored, reason):
    # A revocation committed before the decision (the re-read finds no active
    # key), a legacy_full key without a declared scope, or a key that no longer
    # matches the authenticated one: refused, nothing written.
    entry = _entry(tier="T1")
    directory = Directory(**{OWNER: MEMBER})
    _, agent, uow, _ = _decide_harness(
        directory,
        entries=[entry],
        governance=BASELINE,
        service_keys=_keys(stored) if stored is not None else {},
    )
    key = _key()
    with pytest.raises(ApprovalForbidden) as refused:
        await agent.decide_approval(
            approval_id=entry.approval_id,
            owner_scope=OwnerScope.team(OWNER, TEAM),
            decision="approved",
            principal=_actor(key),
            service_key=key,
        )
    assert refused.value.data == {"code": "APPROVER_NOT_ELIGIBLE", "reason": reason}
    assert directory.journal[:3] == ["begin", f"lock:{TEAM}:shared", "key:k-1"]
    uow.execution_commands.receive.assert_not_called()
    uow.approval_audit.append.assert_not_awaited()
