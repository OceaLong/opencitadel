"""P4-A06: a T2 approval needs ``governance.quorum`` distinct approvals.

Waiting model A: the first approval of a T2 records ``ApprovalQuorumProgress``
and leaves the approval pending (no ``RunResumed``); the vote that reaches the
quorum emits ``ApprovalDecided`` (+ ``RunResumed`` when the Run is parked);
the same approver twice is refused; any ``rejected`` settles it at once. In an
approval batch every T2 item collects its own quorum while the other items
settle normally.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from app.domain.execution.aggregate import replay
from app.domain.execution.commands import CommandEnvelope
from app.domain.execution.events import StoredEvent
from app.domain.execution.run import (
    InvalidRunTransitionError,
    RunAggregate,
    RunFamily,
    RunState,
    RunStatus,
)
from app.domain.execution.serialization import canonical_json_bytes, canonical_state_hash
from app.domain.execution.tool_contract import ToolApprovalSubject
from app.domain.runtime_policy import (
    ActiveExecutionPolicy,
    ExecutionPolicy,
    ExecutionPolicyRevision,
    RuntimePolicyHead,
    derive_run_policy_snapshot,
    policy_digest,
)
from app.domain.runtime_policy.execution import GovernanceExecutionPolicy
from tests.app.domain.execution.test_universal_run import CORRELATION_ID, RUN_ID

aggregate = RunAggregate()
NOW = datetime(2026, 12, 1, 8, tzinfo=UTC)
TEAM = "team-1"
ORIGIN = UUID("50000000-0000-0000-0000-000000000001")
BATCH_ID = UUID("80000000-0000-0000-0000-0000000000b1")
REVISION = "sha256:" + "1" * 64
INPUT = "sha256:" + "2" * 64


def _snapshot(quorum: int, family: RunFamily = RunFamily.AGENT) -> dict:
    policy = ExecutionPolicy(governance=GovernanceExecutionPolicy(tiers="template", quorum=quorum))
    revision_id = UUID("10000000-0000-0000-0000-000000000004")
    active = ActiveExecutionPolicy(
        head=RuntimePolicyHead(
            version=1,
            execution_revision_id=revision_id,
            operations_revision_id=UUID("10000000-0000-0000-0000-000000000005"),
            updated_by="test",
            updated_at=NOW,
        ),
        revision=ExecutionPolicyRevision(
            id=revision_id,
            sequence=1,
            schema_version=1,
            policy=policy,
            digest=policy_digest(1, policy),
            created_by="test",
            note="quorum test",
            created_at=NOW,
        ),
    )
    return derive_run_policy_snapshot(active, family).model_dump(mode="json")


def _command(command_type: str, payload: dict, *, version: int = 1) -> CommandEnvelope:
    return CommandEnvelope(
        command_id=uuid4(),
        command_type=command_type,
        command_schema_version=version,
        stream_type="run",
        stream_id=str(RUN_ID),
        expected_stream_version=None,
        owner_user_id=None,
        team_id=TEAM,
        correlation_id=CORRELATION_ID,
        causation_id=None,
        issued_at=NOW,
        payload=payload,
    )


class Run:
    """A team Run's event stream, decided and replayed through the real aggregate."""

    def __init__(self, *, quorum: int = 2, family: RunFamily = RunFamily.AGENT) -> None:
        self.events: list[StoredEvent] = []
        self.apply(
            _command(
                "CreateRun",
                {
                    "family": family.value,
                    "source_entity_type": "session",
                    "source_entity_id": "session-1",
                    "parent_run_id": None,
                    "semantic_payload": {},
                    "policy_snapshot": _snapshot(quorum, family),
                },
            )
        )
        self.apply(_command("StartRun", {}))

    @property
    def state(self) -> RunState:
        return replay(aggregate, self.events, stream_id=str(RUN_ID)).state

    def decide(self, envelope: CommandEnvelope):
        return aggregate.decide(self.state, envelope)

    def apply(self, envelope: CommandEnvelope) -> list[str]:
        decision = self.decide(envelope)
        for item in decision.events:
            version = len(self.events) + 1
            self.events.append(
                StoredEvent(
                    position=version,
                    event_id=UUID(int=version),
                    stream_type="run",
                    stream_id=str(RUN_ID),
                    stream_version=version,
                    event_type=item.event_type,
                    event_schema_version=item.event_schema_version,
                    public_payload=item.public_payload,
                    internal_payload=item.internal_payload,
                    secret_ref=item.secret_ref,
                    owner_user_id=None,
                    team_id=TEAM,
                    correlation_id=CORRELATION_ID,
                    causation_id=UUID(int=100 + version),
                    occurred_at=NOW + timedelta(seconds=version),
                    prev_hash="0" * 64,
                    event_hash=f"{version:064x}",
                )
            )
        return [item.event_type for item in decision.events]


def _subject(index: int) -> ToolApprovalSubject:
    return ToolApprovalSubject(
        invocation_id=UUID(f"70000000-0000-0000-0000-{index:012d}"),
        originating_activity_id=ORIGIN,
        tool_call_id=f"call-{index}",
        tool_name="rollback_release",
        contract_ref="tool:rollback_release",
        contract_object_digest="1" * 64,
        contract_digest="2" * 64,
        arguments_digest=f"{index:064x}",
        target_digest="3" * 64,
        scope_digest="4" * 64,
        authorization_epoch="5" * 64,
    )


def _approval_id(index: int) -> UUID:
    return UUID(f"a0000000-0000-0000-0000-{index:012d}")


def _activity_id(index: int) -> UUID:
    return UUID(f"60000000-0000-0000-0000-{index:012d}")


def _approval(index: int, tier: str | None) -> dict:
    subject = _subject(index)
    policy = (
        {"tier": tier, "policy_revision_digest": REVISION, "policy_input_digest": INPUT}
        if tier
        else {}
    )
    return {
        "approval_id": str(_approval_id(index)),
        "subject_activity_id": str(_activity_id(index)),
        "approval_kind": "tool_effect",
        "risk_summary": "irreversible rollback",
        "subject_label": "rollback_release",
        "subject": subject.model_dump(mode="json"),
        "subject_digest": subject.digest,
        **policy,
    }


def _request(run: Run, index: int = 0, *, tier: str | None = "T2") -> None:
    run.apply(_command("RequestApproval", _approval(index, tier), version=3))


def _vote(
    index: int,
    actor: str,
    decision: str = "approved",
    *,
    revoked: tuple[str, ...] = (),
) -> CommandEnvelope:
    return _command(
        "DecideApproval",
        {
            "approval_id": str(_approval_id(index)),
            "decision": decision,
            "actor_user_id": actor,
            "feedback": "",
            "expected_subject_digest": _subject(index).digest,
            "batch_id": None,
            "revoked_approvers": list(revoked),
        },
        version=4,
    )


def _quorum(state: RunState) -> tuple[tuple[UUID, str], ...]:
    return state.approval_quorum


# ---------------------------------------------------------------------------
# Single approval
# ---------------------------------------------------------------------------


def test_first_admin_approval_yields_quorum_1_of_2_and_no_resume():  # P4-A06
    run = Run()
    _request(run)
    assert (run.state.status, run.state.wait_reason) == (RunStatus.WAITING, "approval")

    assert run.apply(_vote(0, "admin-a")) == ["ApprovalQuorumProgress"]
    progress = run.events[-1].public_payload
    assert progress["approvals"] == 1
    assert progress["required"] == 2
    assert progress["actor_user_id"] == "admin-a"
    state = run.state
    # Not executed: still parked on the same pending approval.
    assert (state.status, state.wait_reason) == (RunStatus.WAITING, "approval")
    assert [item.approval_id for item in state.pending_approvals] == [_approval_id(0)]
    assert state.approval_decisions == ()
    assert _quorum(state) == ((_approval_id(0), "admin-a"),)


def test_second_distinct_admin_approval_resumes():  # P4-A06
    run = Run()
    _request(run)
    run.apply(_vote(0, "admin-a"))

    assert run.apply(_vote(0, "admin-b")) == [
        "ApprovalDecided",
        "RunResumed",
    ]
    state = run.state
    assert state.status == RunStatus.RUNNING
    assert state.pending_approvals == ()
    assert state.approval_decisions == ((_approval_id(0), "approved", ""),)
    assert run.events[-2].public_payload["actor_user_id"] == "admin-b"
    assert _quorum(state) == ()


def test_same_admin_twice_rejected():  # P4-A06
    run = Run()
    _request(run)
    run.apply(_vote(0, "admin-a"))

    with pytest.raises(InvalidRunTransitionError, match="duplicate approver"):
        run.decide(_vote(0, "admin-a"))
    # Never counted: the approval still waits for a second approver.
    assert _quorum(run.state) == ((_approval_id(0), "admin-a"),)


@pytest.mark.parametrize("prior_votes", [0, 1])
def test_any_rejected_terminates_immediately(prior_votes: int):
    run = Run()
    _request(run)
    if prior_votes:
        run.apply(_vote(0, "admin-a"))

    assert run.apply(_vote(0, "admin-b", "rejected")) == [
        "ApprovalDecided",
        "RunCancelled",
    ]
    state = run.state
    assert state.status == RunStatus.CANCELLED
    assert state.approval_decisions == ((_approval_id(0), "rejected", ""),)
    assert _quorum(state) == ()


def test_prior_approver_may_still_reject():
    # Withdrawing consent is never a duplicate approval.
    run = Run()
    _request(run)
    run.apply(_vote(0, "admin-a"))
    assert run.apply(_vote(0, "admin-a", "rejected"))[0] == "ApprovalDecided"
    assert run.state.status == RunStatus.CANCELLED


def test_vote_of_a_voter_who_lost_standing_is_dropped_and_approval_keeps_waiting():
    run = Run()
    _request(run)
    run.apply(_vote(0, "admin-a"))

    # admin-a left the approver group: the second vote's transaction re-checked
    # them and revoked their vote, so it no longer counts.
    assert run.apply(_vote(0, "admin-b", revoked=("admin-a",))) == ["ApprovalQuorumProgress"]
    progress = run.events[-1].public_payload
    assert progress["approvals"] == 1
    assert progress["approvers"] == ["admin-b"]
    assert progress["dropped_approvers"] == ["admin-a"]
    state = run.state
    assert (state.status, state.wait_reason) == (RunStatus.WAITING, "approval")
    assert _quorum(state) == ((_approval_id(0), "admin-b"),)

    # A dropped voter who regained standing may approve again.
    assert run.apply(_vote(0, "admin-a"))[0] == "ApprovalDecided"


def test_a_vote_the_deciding_read_did_not_see_is_never_dropped():
    # admin-b's transaction read the voters before admin-a's vote was applied
    # (lagging read): it revokes nobody, so admin-a's vote still counts.
    run = Run()
    _request(run)
    run.apply(_vote(0, "admin-a"))
    assert run.apply(_vote(0, "admin-b", revoked=())) == ["ApprovalDecided", "RunResumed"]


def test_frozen_governance_quorum_of_three_needs_three_distinct_approvers():
    run = Run(quorum=3)
    _request(run)
    assert run.apply(_vote(0, "a")) == ["ApprovalQuorumProgress"]
    assert run.apply(_vote(0, "b")) == ["ApprovalQuorumProgress"]
    assert run.events[-1].public_payload["approvals"] == 2
    assert run.events[-1].public_payload["required"] == 3
    assert run.apply(_vote(0, "c")) == ["ApprovalDecided", "RunResumed"]


@pytest.mark.parametrize("tier", ["T1", None])
def test_t1_and_pre_policy_approvals_still_settle_on_one_approval(tier: str | None):
    run = Run()
    _request(run, tier=tier)
    assert run.apply(_vote(0, "admin-a")) == ["ApprovalDecided", "RunResumed"]
    assert run.state.approval_quorum == ()


def test_t2_clarification_card_is_answered_once():
    # The requester answers the card; the quorum applies to the final approval.
    run = Run()
    run.apply(
        _command(
            "RequestApproval",
            {
                **{
                    key: value
                    for key, value in _approval(0, "T2").items()
                    if key not in {"subject", "subject_digest"}
                },
                "approval_kind": "clarification",
            },
            version=3,
        )
    )
    assert run.state.pending_approvals[0].required_approvals == 1
    vote = _vote(0, "requester")
    vote = vote.model_copy(update={"payload": {**vote.payload, "expected_subject_digest": None}})
    assert run.apply(vote) == ["ApprovalDecided", "RunResumed"]


def test_expiry_clears_the_collected_votes():
    run = Run()
    _request(run)
    run.apply(_vote(0, "admin-a"))
    events = run.apply(_command("ExpireApproval", {"approval_id": str(_approval_id(0))}))
    assert events[0] == "ApprovalExpired"
    assert run.state.approval_quorum == ()


def test_v3_vote_upcasts_with_no_revoked_approvers():
    version, payload = aggregate.command_registry.upcast(
        "DecideApproval",
        3,
        {
            "approval_id": str(_approval_id(0)),
            "decision": "approved",
            "actor_user_id": "admin-a",
            "feedback": "",
            "expected_subject_digest": None,
            "batch_id": None,
        },
    )
    assert version == 4
    assert list(payload["revoked_approvers"]) == []


# ---------------------------------------------------------------------------
# Approval batch (model A): each T2 item collects its own quorum
# ---------------------------------------------------------------------------


def _call(index: int) -> dict:
    return {
        "activity_id": str(_activity_id(index)),
        "invocation_id": str(_subject(index).invocation_id),
        "activity_type": "tool.call",
        "timeout_at": (NOW + timedelta(minutes=5)).isoformat(),
        "input_digest": "a" * 64,
        "requires_approval": True,
        "dispatch_now": False,
    }


def _batch_run(tiers: tuple[str, ...]) -> Run:
    run = Run()
    run.apply(
        _command(
            "DeclareRoundBatch",
            {
                "round_index": 1,
                "originating_activity_id": str(ORIGIN),
                "calls": [_call(index) for index in range(len(tiers))],
                "batch_id": str(BATCH_ID),
                "approvals": [_approval(index, tier) for index, tier in enumerate(tiers)],
            },
            version=2,
        )
    )
    run.apply(_command("WaitRun", {"reason": "approval"}))
    return run


def _batch_vote(
    actor: str, items: list[tuple[int, str]], *, revoked: tuple[str, ...] = ()
) -> CommandEnvelope:
    return _command(
        "DecideApprovalBatch",
        {
            "batch_id": str(BATCH_ID),
            "actor_user_id": actor,
            "decisions": [
                {
                    "approval_id": str(_approval_id(index)),
                    "expected_subject_digest": _subject(index).digest,
                    "decision": decision,
                    "feedback": "",
                    "revoked_approvers": list(revoked),
                }
                for index, decision in items
            ],
        },
        version=2,
    )


def test_batch_t2_item_collects_votes_while_t1_item_settles():
    run = _batch_run(("T1", "T2"))
    assert [item.required_approvals for item in run.state.pending_approvals] == [1, 2]

    assert run.apply(_batch_vote("admin-a", [(0, "approved"), (1, "approved")])) == [
        "ApprovalDecided",
        "ApprovalQuorumProgress",
        "RunResumed",
    ]
    state = run.state
    # The T1 item is released; the T2 item keeps the Run's approval pending.
    assert state.status == RunStatus.RUNNING
    assert [item.approval_id for item in state.pending_approvals] == [_approval_id(1)]
    assert state.approval_decisions == ((_approval_id(0), "approved", ""),)
    assert _quorum(state) == ((_approval_id(1), "admin-a"),)

    # A second distinct approver completes the T2 item.
    assert run.apply(_batch_vote("admin-b", [(1, "approved")])) == ["ApprovalDecided"]
    assert run.state.pending_approvals == ()


def test_batch_of_only_unfinished_t2_votes_does_not_resume():
    run = _batch_run(("T2", "T2"))
    assert run.apply(_batch_vote("admin-a", [(0, "approved"), (1, "approved")])) == [
        "ApprovalQuorumProgress",
        "ApprovalQuorumProgress",
    ]
    assert (run.state.status, run.state.wait_reason) == (RunStatus.WAITING, "approval")


def test_batch_duplicate_quorum_approver_refuses_the_whole_batch():
    run = _batch_run(("T1", "T2"))
    run.apply(_batch_vote("admin-a", [(1, "approved")]))
    with pytest.raises(InvalidRunTransitionError, match="duplicate approver"):
        run.decide(_batch_vote("admin-a", [(0, "approved"), (1, "approved")]))


def test_batch_rejected_t2_item_terminates_at_once():
    run = _batch_run(("T1", "T2"))
    run.apply(_batch_vote("admin-a", [(1, "approved")]))
    assert run.apply(_batch_vote("admin-b", [(1, "rejected")])) == [
        "ApprovalDecided",
        "RunCancelled",
    ]
    assert run.state.status == RunStatus.CANCELLED


def test_batch_v1_decision_upcasts_every_item():
    version, payload = aggregate.command_registry.upcast(
        "DecideApprovalBatch",
        1,
        {
            "batch_id": str(BATCH_ID),
            "actor_user_id": "admin-a",
            "decisions": [
                {
                    "approval_id": str(_approval_id(0)),
                    "expected_subject_digest": None,
                    "decision": "approved",
                    "feedback": "",
                }
            ],
        },
    )
    assert version == 2
    assert [list(item["revoked_approvers"]) for item in payload["decisions"]] == [[]]


# ---------------------------------------------------------------------------
# Snapshot compatibility (serializer 12)
# ---------------------------------------------------------------------------


def test_v11_and_pre_quorum_v12_snapshots_still_load():
    run = Run()
    _request(run)
    run.apply(_vote(0, "admin-a"))
    current = run.state.model_dump(mode="json")

    # A v12 snapshot written before this change: no approval_quorum and no
    # required_approvals on pending approvals. It parses, but its stored hash no longer matches the
    # current form, so the snapshot store discards it and replays the stream,
    # which rebuilds the votes and the quorum from the events.
    pre_quorum = {key: value for key, value in current.items() if key != "approval_quorum"}
    pre_quorum["pending_approvals"] = [
        {key: value for key, value in item.items() if key != "required_approvals"}
        for item in current["pending_approvals"]
    ]
    loaded = RunState.model_validate(pre_quorum)
    assert loaded.approval_quorum == ()
    assert loaded.pending_approvals[0].required_approvals == 1
    stored_hash = hashlib.sha256(canonical_json_bytes(pre_quorum)).hexdigest()
    assert canonical_state_hash(loaded) != stored_hash
    replayed = replay(aggregate, run.events, stream_id=str(RUN_ID)).state
    assert replayed.approval_quorum == ((_approval_id(0), "admin-a"),)
    assert replayed.pending_approvals[0].required_approvals == 2

    # A v11 snapshot (no policy_evaluations / approval_activities either).
    v11 = {
        key: value
        for key, value in pre_quorum.items()
        if key not in {"policy_evaluations", "approval_activities"}
    }
    assert RunState.model_validate(v11).approval_quorum == ()
