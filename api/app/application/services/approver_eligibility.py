"""Who may decide an approval: approver groups, team roles and the self-approval ban.

Always: auditors never decide; an actor who already approved this approval
(quorum) cannot approve it again; a personal workspace's approvals are its
owner's, and a T2 there can never reach its two-person quorum
(``QUORUM_UNSATISFIABLE``; policy evaluation already denies such requests);
in a team the actor must still be a team member (read under the
team's approver lock, so a removed member or requester cannot decide); a
``clarification`` is always the requester's to answer and a T2 is never
self-approved; ``governance.self_approval == "deny"`` forbids every other
self-approval.

What else applies is keyed on the Run's frozen ``governance.tiers`` (the
governance model has no separate eligibility switch; ``self_approval`` only
switches self-approval off):

* ``baseline``: behaviour-equivalent to the pre-upgrade platform (spec §4.4,
  P4-A01): any team member may decide, and the requester may approve their own
  T1.
* ``template``: only a team OWNER/ADMIN or a member of one of the team's named
  approver groups may decide (P4-A05), and the requester may self-approve only
  when the frozen PolicyDecision permits it (``self_approval_permitted``).
  Approvals requested before that fact was recorded (``None``) use the
  baseline Cedar rule: self-approval only in a personal workspace or for a
  clarification.

Service keys (decision ⑦): a key holding ``approvals:decide`` decides as its
own identity ``service_key:<id>`` but never with more standing than its owner.
It may decide only a T0/T1 approval that needs a single approver and is not a
clarification; it must be bound to the approval's team (or be the personal
owner's unbound key); then the rules above apply to its owner -- a key created
by the Run's requester counts as the requester. Refusals are
``APPROVER_NOT_ELIGIBLE`` with a typed ``reason`` (``SERVICE_KEY_*``), except
the owner's own refusal codes (self-approval, auditor), which pass through.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from app.application.ports.queries import ApprovalInboxEntry
from app.domain.errors import ApprovalForbidden, ForbiddenError
from app.domain.models.scope import OwnerScope, Principal
from app.domain.models.service_api_key import ServiceKeyApprover
from app.domain.models.team import TeamRole
from app.domain.models.user import GlobalRole, UserStatus
from app.domain.repositories.approver_group_repository import ApproverStanding
from app.domain.repositories.execution_usage_repository import QuorumVoter
from app.domain.runtime_policy.execution import GovernanceExecutionPolicy
from app.domain.services.policy.model import RiskTier

APPROVALS_DECIDE_SCOPE = "approvals:decide"

ServiceKeyRefusal = Literal[
    "SERVICE_KEY_TIER_NOT_ALLOWED",
    "SERVICE_KEY_QUORUM_NOT_ALLOWED",
    "SERVICE_KEY_KIND_NOT_ALLOWED",
    "SERVICE_KEY_SCOPE_MISMATCH",
    "SERVICE_KEY_OWNER_NOT_ELIGIBLE",
    "SERVICE_KEY_REVOKED",
    "SERVICE_KEY_SCOPE_MISSING",
]

# Tiers a service key may decide (decision ⑦): never a T2 quorum or a T3.
_SERVICE_KEY_TIERS = frozenset({RiskTier.T0, RiskTier.T1})

EligibilityCode = Literal[
    "OK",
    "SELF_APPROVAL_FORBIDDEN",
    "APPROVER_NOT_ELIGIBLE",
    "QUORUM_DUPLICATE_APPROVER",
    "QUORUM_UNSATISFIABLE",
    "AUDITOR_CANNOT_DECIDE",
]

_TEAM_APPROVER_ROLES = frozenset({TeamRole.OWNER, TeamRole.ADMIN})


@dataclass(frozen=True)
class EligibilityResult:
    eligible: bool
    code: EligibilityCode
    reason: ServiceKeyRefusal | None = None


_OK = EligibilityResult(eligible=True, code="OK")


def _refused(code: EligibilityCode, reason: ServiceKeyRefusal | None = None) -> EligibilityResult:
    return EligibilityResult(eligible=False, code=code, reason=reason)


def _key_refused(reason: ServiceKeyRefusal) -> EligibilityResult:
    return _refused("APPROVER_NOT_ELIGIBLE", reason)


class ApproverDirectory(Protocol):
    async def approver_standing(self, team_id: str, user_id: str) -> ApproverStanding: ...


class ApproverEligibilityService:
    """Pure eligibility rules over a live standing read (bound to the caller's transaction)."""

    def __init__(self, directory: ApproverDirectory) -> None:
        self._directory = directory

    async def check(
        self,
        *,
        actor: Principal,
        approval: ApprovalInboxEntry,
        run_requester_user_id: str | None,
        tier: RiskTier | None,
        self_approval_permitted: bool | None,
        prior_approvers: tuple[str, ...],
        governance: GovernanceExecutionPolicy,
        service_key: ServiceKeyApprover | None = None,
    ) -> EligibilityResult:
        if service_key is not None:
            return await self._check_service_key(
                actor=actor,
                service_key=service_key,
                approval=approval,
                run_requester_user_id=run_requester_user_id,
                tier=tier,
                self_approval_permitted=self_approval_permitted,
                prior_approvers=prior_approvers,
                governance=governance,
            )
        if actor.is_auditor:
            return _refused("AUDITOR_CANNOT_DECIDE")
        if actor.user_id in prior_approvers:
            return _refused("QUORUM_DUPLICATE_APPROVER")
        personal = approval.team_id is None
        if personal and approval.owner_user_id != actor.user_id:
            return _refused("APPROVER_NOT_ELIGIBLE")
        if personal and tier == RiskTier.T2 and approval.approval_kind != "clarification":
            return _refused("QUORUM_UNSATISFIABLE")
        standing = None
        if not personal:
            assert approval.team_id is not None
            standing = await self._directory.approver_standing(approval.team_id, actor.user_id)
            if standing.team_role is None:
                return _refused("APPROVER_NOT_ELIGIBLE")
        template = governance.tiers == "template"
        # Only the owner starts a personal Run, so its requester is the owner
        # even when an old admission carries no signed requester.
        requester = run_requester_user_id or (approval.owner_user_id if personal else None)
        if requester == actor.user_id:
            return self._self_approval(
                approval,
                personal=personal,
                template=template,
                tier=tier,
                self_approval_permitted=self_approval_permitted,
                governance=governance,
            )
        if standing is None or not template:
            return _OK
        if standing.team_role in _TEAM_APPROVER_ROLES or standing.group_member:
            return _OK
        return _refused("APPROVER_NOT_ELIGIBLE")

    async def _check_service_key(
        self,
        *,
        actor: Principal,
        service_key: ServiceKeyApprover,
        approval: ApprovalInboxEntry,
        run_requester_user_id: str | None,
        tier: RiskTier | None,
        self_approval_permitted: bool | None,
        prior_approvers: tuple[str, ...],
        governance: GovernanceExecutionPolicy,
    ) -> EligibilityResult:
        if actor.user_id != service_key.approver_id:
            raise ValueError("a service key decides only as its own approver identity")
        if actor.is_auditor:
            return _refused("AUDITOR_CANNOT_DECIDE")
        # One approver at most: neither the key nor its owner may vote twice.
        if actor.user_id in prior_approvers or service_key.owner_user_id in prior_approvers:
            return _refused("QUORUM_DUPLICATE_APPROVER")
        if tier not in _SERVICE_KEY_TIERS:
            # T2/T3 and approvals recorded before tiers existed (fail closed).
            return _key_refused("SERVICE_KEY_TIER_NOT_ALLOWED")
        if needs_quorum(approval):
            return _key_refused("SERVICE_KEY_QUORUM_NOT_ALLOWED")
        if approval.approval_kind == "clarification":
            return _key_refused("SERVICE_KEY_KIND_NOT_ALLOWED")
        if approval.team_id is not None:
            in_scope = service_key.team_id == approval.team_id
        else:
            in_scope = (
                service_key.team_id is None and approval.owner_user_id == service_key.owner_user_id
            )
        if not in_scope:
            return _key_refused("SERVICE_KEY_SCOPE_MISMATCH")
        # The key's owner under the ordinary rules: same standing read (under
        # the caller's approver lock), same self-approval rules as the requester.
        owner = Principal(user_id=service_key.owner_user_id, global_role=actor.global_role)
        result = await self.check(
            actor=owner,
            approval=approval,
            run_requester_user_id=run_requester_user_id,
            tier=tier,
            self_approval_permitted=self_approval_permitted,
            prior_approvers=prior_approvers,
            governance=governance,
        )
        if result.code == "APPROVER_NOT_ELIGIBLE":
            return _key_refused("SERVICE_KEY_OWNER_NOT_ELIGIBLE")
        return result

    @staticmethod
    def _self_approval(
        approval: ApprovalInboxEntry,
        *,
        personal: bool,
        template: bool,
        tier: RiskTier | None,
        self_approval_permitted: bool | None,
        governance: GovernanceExecutionPolicy,
    ) -> EligibilityResult:
        if approval.approval_kind == "clarification":
            return _OK
        if tier == RiskTier.T2 or governance.self_approval == "deny":
            return _refused("SELF_APPROVAL_FORBIDDEN")
        if not template:
            return _OK
        permitted = self_approval_permitted if self_approval_permitted is not None else personal
        return _OK if permitted else _refused("SELF_APPROVAL_FORBIDDEN")


GovernanceForRun = Callable[[UUID, OwnerScope], Awaitable[GovernanceExecutionPolicy]]


class RunGovernanceSource:
    """The governance a Run froze: its execution policy revision's ``governance``."""

    def __init__(self, *, run_projection, policy_revisions) -> None:
        self._run_projection = run_projection
        self._policy_revisions = policy_revisions

    async def __call__(self, run_id: UUID, owner_scope: OwnerScope) -> GovernanceExecutionPolicy:
        revision_id = await self._run_projection.execution_policy_revision_id(
            run_id=run_id, owner_scope=owner_scope
        )
        if revision_id is None:
            raise ValueError("pending approval does not exist")
        revision = await self._policy_revisions.load_execution_revision(revision_id)
        return revision.policy.governance


@dataclass(frozen=True)
class QuorumVote:
    """What one ``approved`` vote on a quorum approval was cast against.

    ``voters``: the earlier approved votes the deciding transaction saw (event
    stream + command inbox). ``revoked``: those whose voter no longer stands;
    the Run drops exactly these and keeps every other recorded vote.
    """

    voters: tuple[str, ...] = ()
    revoked: tuple[str, ...] = ()


_NO_VOTE = QuorumVote()


def needs_quorum(approval: ApprovalInboxEntry) -> bool:
    """A T2 approval (or one projected with a multi-approval requirement)."""
    return approval.tier == RiskTier.T2.value or (approval.quorum_required or 1) > 1


class ApprovalDecisionGate:
    """Authorizes one reviewer's decisions inside the decision's own unit of work.

    The team's approver lock is taken shared before any standing is read, in
    the transaction that then writes the decision command; standing changes
    take it exclusive. A removal that commits first is therefore seen by the
    read, and one that comes later waits for the decision to commit.

    Quorum (P4-A06): for an ``approved`` vote on a T2 approval the earlier
    votes are read from the formal event stream and the command inbox
    (``ExecutionUsageRepository.approval_quorum``), never from the
    asynchronous approval projection. An earlier voter casting it again is
    refused ``QUORUM_DUPLICATE_APPROVER``; every earlier voter is re-checked
    with the same rules under the same lock, and one who is disabled, gone,
    now an auditor or otherwise no longer eligible is ``revoked``. The vote
    carries ``revoked_approvers`` and the Run drops exactly those (that
    approval keeps waiting); a vote this read did not see is never dropped.
    Other verdicts (``rejected``, ``declined_with_feedback``) are never
    duplicates: a prior approver may still stop the approval.
    """

    def __init__(self, *, governance_for_run: GovernanceForRun) -> None:
        self._governance_for_run = governance_for_run

    async def authorize(
        self,
        uow,
        *,
        actor: Principal,
        owner_scope: OwnerScope,
        run_id: UUID,
        approvals: Sequence[ApprovalInboxEntry],
        verdicts: Sequence[str] | None = None,
        service_key: ServiceKeyApprover | None = None,
    ) -> dict[UUID, QuorumVote]:
        """Refuse with ``ApprovalForbidden``; else each approval's ``QuorumVote``.

        ``verdicts`` pairs with ``approvals`` (default: every one ``approved``).
        ``service_key``: the actor is this key (decision ⑦ rules).
        """
        if verdicts is not None and len(verdicts) != len(approvals):
            raise ValueError("one verdict per approval is required")
        if actor.is_auditor:
            raise ApprovalForbidden("AUDITOR_CANNOT_DECIDE")
        if owner_scope.team_id is not None:
            await uow.approver_groups.lock_team_approvers(owner_scope.team_id, exclusive=False)
        if service_key is not None:
            # Re-read the key in this transaction (share-locked): a revocation
            # or expiry committed before now refuses; a later one waits for us.
            current = await uow.service_api_key.lock_active_for_decision(service_key.key_id)
            if (
                current is None
                or current.owner_user_id != service_key.owner_user_id
                or current.team_id != service_key.team_id
            ):
                raise ApprovalForbidden("APPROVER_NOT_ELIGIBLE", "SERVICE_KEY_REVOKED")
            if not current.declares(APPROVALS_DECIDE_SCOPE):
                # legacy_full never carries approval power (decision ⑦).
                raise ApprovalForbidden("APPROVER_NOT_ELIGIBLE", "SERVICE_KEY_SCOPE_MISSING")
        try:
            requester = await uow.execution_usage.run_requester(owner_scope, run_id)
        except PermissionError as error:
            # A tampered admission must not make anyone "not the requester".
            raise ForbiddenError("Run requester proof is invalid") from error
        except LookupError as error:
            # Only pre-upgrade team Runs may lack the proof; an approval that
            # carries a frozen policy decision is new, so its Run must have one.
            if owner_scope.team_id is not None and any(
                approval.self_approval_permitted is not None for approval in approvals
            ):
                raise ForbiddenError("Run requester proof is missing") from error
            requester = None
        governance = await self._governance_for_run(run_id, owner_scope)
        service = ApproverEligibilityService(uow.approver_groups)
        votes: dict[UUID, QuorumVote] = {}
        for index, approval in enumerate(approvals):
            verdict = verdicts[index] if verdicts is not None else "approved"
            earlier: tuple[QuorumVoter, ...] = ()
            if verdict == "approved" and needs_quorum(approval):
                earlier = tuple(
                    await uow.execution_usage.approval_quorum(
                        owner_scope, run_id, approval.approval_id
                    )
                )

            async def eligible(
                user: Principal,
                prior: tuple[str, ...],
                approval=approval,
                key: ServiceKeyApprover | None = None,
            ):
                return await service.check(
                    actor=user,
                    approval=approval,
                    run_requester_user_id=requester,
                    tier=RiskTier(approval.tier) if approval.tier else None,
                    self_approval_permitted=approval.self_approval_permitted,
                    prior_approvers=prior,
                    governance=governance,
                    service_key=key,
                )

            voters = tuple(voter.user_id for voter in earlier)
            result = await eligible(actor, voters, key=service_key)
            if not result.eligible:
                raise ApprovalForbidden(result.code, result.reason)
            # Re-check every earlier voter now, in this transaction.
            revoked = [
                voter.user_id
                for voter in earlier
                if (principal := _current_principal(voter)) is None
                or not (await eligible(principal, ())).eligible
            ]
            votes[approval.approval_id] = (
                QuorumVote(voters=voters, revoked=tuple(revoked)) if earlier else _NO_VOTE
            )
        return votes


def _current_principal(voter: QuorumVoter) -> Principal | None:
    """The voter's account as it is now; None when gone, disabled or unreadable."""
    if voter.status != UserStatus.ACTIVE.value or voter.global_role is None:
        return None
    try:
        role = GlobalRole(voter.global_role)
    except ValueError:
        return None
    return Principal(user_id=voter.user_id, global_role=role)


__all__ = [
    "ApprovalDecisionGate",
    "ApproverDirectory",
    "ApproverEligibilityService",
    "ApproverStanding",
    "EligibilityCode",
    "EligibilityResult",
    "QuorumVote",
    "RunGovernanceSource",
    "ServiceKeyRefusal",
    "needs_quorum",
]
