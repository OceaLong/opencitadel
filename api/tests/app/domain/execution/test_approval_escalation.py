"""P4-A07: approval escalation timers and the frozen ``governance.on_expire``.

``RequestApproval`` (and a round's approval batch) schedules one
``EscalateApproval`` timer per escalation level: the first level of
``governance.escalation.chain`` is the audience the request already notified,
every later level fires from ``issued_at + ttl * at_fraction`` onwards (the
remaining time split evenly), the ``webhook`` level only when a URL is set.
A timer that fires while the approval is still pending emits
``ApprovalEscalated``; after a decision it is inert. Expiry follows
``on_expire``: ``cancel_run`` (default, unchanged), ``decline_with_feedback``
(the call is declined, the Run resumes) or ``extend_once`` (one more TTL, then
``decline_with_feedback``). Timers never cancel each other.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from app.domain.execution.aggregate import replay
from app.domain.execution.commands import CommandEnvelope
from app.domain.execution.events import StoredEvent
from app.domain.execution.run import (
    APPROVAL_EXPIRY_ACTOR,
    RunAggregate,
    RunFamily,
    RunState,
    RunStatus,
)
from app.domain.runtime_policy import (
    ActiveExecutionPolicy,
    ExecutionPolicy,
    ExecutionPolicyRevision,
    RuntimePolicyHead,
    derive_run_policy_snapshot,
    policy_digest,
)
from app.domain.runtime_policy.execution import (
    GovernanceEscalationPolicy,
    GovernanceExecutionPolicy,
)
from tests.app.domain.execution.test_approval_quorum import (
    BATCH_ID,
    ORIGIN,
    _approval,
    _approval_id,
    _call,
    _subject,
)
from tests.app.domain.execution.test_universal_run import CORRELATION_ID, RUN_ID

aggregate = RunAggregate()
NOW = datetime(2026, 12, 1, 8, tzinfo=UTC)
TEAM = "team-1"
TERMINAL = frozenset({"RunCompleted", "RunFailed", "RunCancelled"})
WEBHOOK = "https://hooks.example.com/approvals?token=secret"


def _snapshot(governance: GovernanceExecutionPolicy | None, family: RunFamily) -> dict:
    policy = ExecutionPolicy(governance=governance or GovernanceExecutionPolicy())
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
            note="escalation test",
            created_at=NOW,
        ),
    )
    return derive_run_policy_snapshot(active, family).model_dump(mode="json")


def _command(
    command_type: str, payload: dict, *, version: int = 1, issued_at: datetime = NOW
) -> CommandEnvelope:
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
        issued_at=issued_at,
        payload=payload,
    )


class Run:
    """A team Run driven through the real aggregate; timers are kept by id."""

    def __init__(
        self,
        *,
        on_expire: str | None = None,
        webhook_url: str | None = None,
        family: RunFamily = RunFamily.AGENT,
        governance: GovernanceExecutionPolicy | None = None,
    ) -> None:
        if governance is None:
            fields: dict = {"tiers": "template"}
            if on_expire is not None:
                fields["on_expire"] = on_expire
            if webhook_url is not None:
                fields["escalation"] = GovernanceEscalationPolicy(webhook_url=webhook_url)
            governance = GovernanceExecutionPolicy(**fields)
        self.events: list[StoredEvent] = []
        self.timers: dict[UUID, object] = {}
        self.apply(
            _command(
                "CreateRun",
                {
                    "family": family.value,
                    "source_entity_type": "session",
                    "source_entity_id": "session-1",
                    "parent_run_id": None,
                    "semantic_payload": {},
                    "policy_snapshot": _snapshot(governance, family),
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
        for timer in decision.scheduled_commands:
            assert timer.timer_id not in self.timers, "timer identity reused"
            self.timers[timer.timer_id] = timer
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
                    occurred_at=envelope.issued_at,
                    prev_hash="0" * 64,
                    event_hash=f"{version:064x}",
                )
            )
        return [item.event_type for item in decision.events]

    def timers_of(self, command_type: str) -> list:
        return sorted(
            (item for item in self.timers.values() if item.command.command_type == command_type),
            key=lambda item: item.due_at,
        )

    def fire(self, timer) -> list[str]:
        return self.apply(timer.command)

    def last(self, event_type: str) -> dict:
        return next(
            item.public_payload for item in reversed(self.events) if item.event_type == event_type
        )


def _request(run: Run, index: int = 0, *, tier: str = "T1", ttl: int = 60, **extra) -> None:
    run.apply(
        _command(
            "RequestApproval", {**_approval(index, tier), "ttl_minutes": ttl, **extra}, version=3
        )
    )


def _vote(index: int, actor: str, decision: str = "approved") -> CommandEnvelope:
    return _command(
        "DecideApproval",
        {
            "approval_id": str(_approval_id(index)),
            "decision": decision,
            "actor_user_id": actor,
            "feedback": "",
            "expected_subject_digest": _subject(index).digest,
            "batch_id": None,
            "revoked_approvers": [],
        },
        version=4,
    )


def _batch_run(tiers: tuple[str, ...], **kwargs) -> Run:
    run = Run(**kwargs)
    run.apply(
        _command(
            "DeclareRoundBatch",
            {
                "round_index": 1,
                "originating_activity_id": str(ORIGIN),
                "calls": [_call(index) for index in range(len(tiers))],
                "batch_id": str(BATCH_ID),
                "approvals": [_approval(index, tier) for index, tier in enumerate(tiers)],
                "ttl_minutes": 60,
            },
            version=2,
        )
    )
    run.apply(_command("WaitRun", {"reason": "approval"}))
    return run


# ---------------------------------------------------------------------------
# Escalation timers
# ---------------------------------------------------------------------------


def test_escalation_timer_due_at_is_75_percent_of_ttl():
    run = Run()
    _request(run, ttl=60)

    escalations = run.timers_of("EscalateApproval")
    # Default chain approver_group -> team_owner -> webhook: the request already
    # reached the approver group; no webhook URL, so only team_owner escalates.
    assert [item.command.payload["level"] for item in escalations] == ["team_owner"]
    assert escalations[0].due_at == NOW + timedelta(minutes=45)
    assert escalations[0].command.issued_at == escalations[0].due_at
    assert escalations[0].cancellation_event_types == TERMINAL
    [expiry] = run.timers_of("ExpireApproval")
    assert expiry.due_at == NOW + timedelta(minutes=60)


def test_webhook_level_follows_team_owner_when_a_url_is_configured():
    run = Run(webhook_url=WEBHOOK)
    _request(run, ttl=60)

    escalations = run.timers_of("EscalateApproval")
    assert [(item.command.payload["level"], item.due_at) for item in escalations] == [
        ("team_owner", NOW + timedelta(minutes=45)),
        ("webhook", NOW + timedelta(minutes=52, seconds=30)),
    ]
    # The URL lives in the frozen governance only, never in a command or event.
    assert all("url" not in str(item.command.payload) for item in escalations)


def test_escalation_fires_approval_escalated_team_owner_when_still_pending():  # P4-A07
    run = Run()
    _request(run, tier="T2")
    [escalation] = run.timers_of("EscalateApproval")

    assert run.fire(escalation) == ["ApprovalEscalated"]
    payload = run.last("ApprovalEscalated")
    assert payload == {
        "approval_id": str(_approval_id(0)),
        "level": "team_owner",
        "batch_id": None,
        "tier": "T2",
    }
    # Escalation is a notice only: the approval still waits.
    state = run.state
    assert (state.status, state.wait_reason) == (RunStatus.WAITING, "approval")
    assert [item.approval_id for item in state.pending_approvals] == [_approval_id(0)]


def test_escalation_after_the_decision_is_inert():
    run = Run()
    _request(run)
    run.apply(_vote(0, "admin-a"))
    [escalation] = run.timers_of("EscalateApproval")

    assert run.fire(escalation) == []
    [expiry] = run.timers_of("ExpireApproval")
    assert run.fire(expiry) == []


def test_clarification_cards_do_not_escalate():
    run = Run()
    clarification = {
        key: value
        for key, value in _approval(0, "T1").items()
        if key not in {"subject", "subject_digest"}
    }
    run.apply(
        _command(
            "RequestApproval",
            {**clarification, "approval_kind": "clarification", "ttl_minutes": 60},
            version=3,
        )
    )
    assert run.timers_of("EscalateApproval") == []


def test_timers_of_two_approvals_never_cancel_each_other():
    run = Run(webhook_url=WEBHOOK)
    _request(run, 0)
    run.apply(_command("ResumeRun", {}))
    _request(run, 1)

    # Distinct identities per approval and level; only Run termination cancels.
    assert len(run.timers) == 6
    assert all(item.cancellation_event_types == TERMINAL for item in run.timers.values())
    assert all(item.cancellation_activity_id is None for item in run.timers.values())

    # Deciding approval 0 leaves approval 1's escalation live.
    run.apply(_vote(0, "admin-a"))
    second = [
        item
        for item in run.timers_of("EscalateApproval")
        if item.command.payload["approval_id"] == str(_approval_id(1))
    ]
    assert run.fire(second[0]) == ["ApprovalEscalated"]


def test_a_run_without_a_frozen_policy_does_not_escalate():
    # Legacy Runs created before policy snapshots existed keep the plain timeout.
    state = Run().state.model_copy(update={"policy_snapshot": None})
    decision = aggregate.decide(
        state, _command("RequestApproval", {**_approval(0, "T1"), "ttl_minutes": 60}, version=3)
    )
    assert [item.command.command_type for item in decision.scheduled_commands] == ["ExpireApproval"]


# ---------------------------------------------------------------------------
# on_expire
# ---------------------------------------------------------------------------


def test_default_on_expire_is_cancel_run():
    assert GovernanceExecutionPolicy().on_expire == "cancel_run"


def test_expire_cancel_run_keeps_legacy_behavior():
    run = Run()  # default governance
    _request(run)
    [expiry] = run.timers_of("ExpireApproval")

    assert run.fire(expiry) == ["ApprovalExpired", "RunCancelled"]
    state = run.state
    assert state.status == RunStatus.CANCELLED
    assert state.approval_decisions == ((_approval_id(0), "expired", ""),)


def test_expire_default_declines_with_feedback_and_run_resumes():  # P4-A07
    # The platform default is cancel_run (ruling); P4-A07 runs under a
    # governance that selects decline_with_feedback.
    run = Run(on_expire="decline_with_feedback")
    _request(run)
    [expiry] = run.timers_of("ExpireApproval")

    assert run.fire(expiry) == ["ApprovalExpired", "ApprovalDecided", "RunResumed"]
    decided = run.last("ApprovalDecided")
    assert decided["decision"] == "declined_with_feedback"
    assert decided["actor_user_id"] == APPROVAL_EXPIRY_ACTOR == "system:approval-expiry"
    assert decided["feedback"] == "approval expired"
    assert decided["expected_subject_digest"] == _subject(0).digest
    state = run.state
    assert state.status == RunStatus.RUNNING
    assert state.pending_approvals == ()
    assert state.approval_decisions == (
        (_approval_id(0), "declined_with_feedback", "approval expired"),
    )


def test_expired_t2_with_one_vote_declines_and_clears_its_votes():
    run = Run(on_expire="decline_with_feedback")
    _request(run, tier="T2")
    run.apply(_vote(0, "admin-a"))
    assert run.state.approval_quorum == ((_approval_id(0), "admin-a"),)
    [expiry] = run.timers_of("ExpireApproval")

    assert run.fire(expiry) == ["ApprovalExpired", "ApprovalDecided", "RunResumed"]
    assert run.state.approval_quorum == ()


def test_expired_clarification_still_cancels_under_decline():
    # A declined clarification would hand "approval expired" to the tool as the
    # picked option; clarifications keep the cancel semantics.
    run = Run(on_expire="decline_with_feedback")
    clarification = {
        key: value
        for key, value in _approval(0, "T1").items()
        if key not in {"subject", "subject_digest"}
    }
    run.apply(
        _command(
            "RequestApproval",
            {**clarification, "approval_kind": "clarification", "ttl_minutes": 60},
            version=3,
        )
    )
    [expiry] = run.timers_of("ExpireApproval")
    assert run.fire(expiry) == ["ApprovalExpired", "RunCancelled"]


def test_remediation_expiry_declines_under_decline():
    # The remediation planner ends the Run unsent on a declined step.
    run = Run(on_expire="decline_with_feedback", family=RunFamily.REMEDIATION)
    _request(run)
    [expiry] = run.timers_of("ExpireApproval")
    assert run.fire(expiry) == ["ApprovalExpired", "ApprovalDecided", "RunResumed"]


def test_other_workflow_family_expiry_cancels_under_decline():
    # Families without a decline-aware planner keep the cancel semantics.
    run = Run(on_expire="decline_with_feedback", family=RunFamily.PATROL)
    _request(run)
    [expiry] = run.timers_of("ExpireApproval")
    assert run.fire(expiry) == ["ApprovalExpired", "RunCancelled"]


def test_extend_once_reschedules_exactly_once():
    run = Run(on_expire="extend_once")
    _request(run, ttl=60)
    [first] = run.timers_of("ExpireApproval")

    assert run.fire(first) == ["ApprovalExtended"]
    extended = run.last("ApprovalExtended")
    new_expires_at = first.due_at + timedelta(minutes=60)
    assert extended == {
        "approval_id": str(_approval_id(0)),
        "new_expires_at": new_expires_at.isoformat().replace("+00:00", "Z"),
        "batch_id": None,
    }
    expiries = run.timers_of("ExpireApproval")
    assert len(expiries) == 2
    second = expiries[1]
    assert second.timer_id != first.timer_id
    assert second.due_at == new_expires_at
    assert second.cancellation_event_types == TERMINAL
    assert (run.state.status, run.state.wait_reason) == (RunStatus.WAITING, "approval")

    # The second expiry declines with feedback and schedules nothing more.
    assert run.fire(second) == ["ApprovalExpired", "ApprovalDecided", "RunResumed"]
    assert len(run.timers_of("ExpireApproval")) == 2
    assert run.state.status == RunStatus.RUNNING


def test_extended_approval_can_still_be_decided_and_later_timers_are_inert():
    run = Run(on_expire="extend_once")
    _request(run)
    run.fire(run.timers_of("ExpireApproval")[0])
    assert run.apply(_vote(0, "admin-a")) == ["ApprovalDecided", "RunResumed"]
    assert run.fire(run.timers_of("ExpireApproval")[1]) == []


def test_expire_v2_command_upcasts_to_a_first_expiry():
    version, payload = aggregate.command_registry.upcast(
        "ExpireApproval", 2, {"approval_id": str(_approval_id(0)), "batch_id": None}
    )
    assert version == 4
    assert payload["deferrals"] == 0
    assert payload["ttl_minutes"] is None
    assert payload["extended"] is False


# ---------------------------------------------------------------------------
# Approval batches: one batch timer; expiry and escalation apply per item
# ---------------------------------------------------------------------------


def test_batch_escalation_escalates_every_still_pending_item():
    run = _batch_run(("T1", "T1"))
    [escalation] = run.timers_of("EscalateApproval")
    assert escalation.due_at == NOW + timedelta(minutes=45)
    assert escalation.command.payload["batch_id"] == str(BATCH_ID)

    run.apply(
        _command(
            "DecideApprovalBatch",
            {
                "batch_id": str(BATCH_ID),
                "actor_user_id": "admin-a",
                "decisions": [
                    {
                        "approval_id": str(_approval_id(0)),
                        "expected_subject_digest": _subject(0).digest,
                        "decision": "approved",
                        "feedback": "",
                        "revoked_approvers": [],
                    }
                ],
            },
            version=2,
        )
    )
    assert run.fire(escalation) == ["ApprovalEscalated"]
    assert run.last("ApprovalEscalated")["approval_id"] == str(_approval_id(1))
    assert run.last("ApprovalEscalated")["batch_id"] == str(BATCH_ID)


def test_batch_partially_approved_t2_expiry_declines_each_pending_item():
    run = _batch_run(("T1", "T2"), on_expire="decline_with_feedback")
    run.apply(
        _command(
            "DecideApprovalBatch",
            {
                "batch_id": str(BATCH_ID),
                "actor_user_id": "admin-a",
                "decisions": [
                    {
                        "approval_id": str(_approval_id(1)),
                        "expected_subject_digest": _subject(1).digest,
                        "decision": "approved",
                        "feedback": "",
                        "revoked_approvers": [],
                    }
                ],
            },
            version=2,
        )
    )
    assert run.state.approval_quorum == ((_approval_id(1), "admin-a"),)
    [expiry] = run.timers_of("ExpireApproval")

    assert run.fire(expiry) == [
        "ApprovalExpired",
        "ApprovalExpired",
        "ApprovalBatchExpired",
        "ApprovalDecided",
        "ApprovalDecided",
        "RunResumed",
    ]
    state = run.state
    assert state.status == RunStatus.RUNNING
    assert state.approval_quorum == ()
    assert {decision for _, decision, _ in state.approval_decisions} == {"declined_with_feedback"}


def test_batch_extend_once_extends_the_whole_batch_once():
    run = _batch_run(("T1", "T1"), on_expire="extend_once")
    [first] = run.timers_of("ExpireApproval")
    assert run.fire(first) == ["ApprovalExtended", "ApprovalExtended"]
    second = run.timers_of("ExpireApproval")[1]
    assert second.command.payload["batch_id"] == str(BATCH_ID)
    assert second.command.payload["extended"] is True
    assert run.fire(second)[-1] == "RunResumed"


def test_batch_cancel_run_default_is_unchanged():
    run = _batch_run(("T1", "T1"))
    [expiry] = run.timers_of("ExpireApproval")
    assert run.fire(expiry) == [
        "ApprovalExpired",
        "ApprovalExpired",
        "ApprovalBatchExpired",
        "RunCancelled",
    ]


@pytest.mark.parametrize("on_expire", ["cancel_run", "decline_with_feedback", "extend_once"])
def test_terminal_run_makes_every_approval_timer_inert(on_expire: str):
    run = Run(on_expire=on_expire, webhook_url=WEBHOOK)
    _request(run)
    run.apply(_command("CancelRun", {"reason": "user"}))
    for timer in list(run.timers.values()):
        assert run.fire(timer) == []


# ---------------------------------------------------------------------------
# Final review I3: a timer firing while the Run waits for something else
# ---------------------------------------------------------------------------


def _waiting_elsewhere(run: Run, reason: str) -> None:
    """The approval stays pending while the Run parks for another reason."""
    run.apply(_command("ResumeRun", {}))
    run.apply(_command("WaitRun", {"reason": reason}))
    assert (run.state.status, run.state.wait_reason) == (RunStatus.WAITING, reason)
    assert [item.approval_id for item in run.state.pending_approvals] == [_approval_id(0)]


@pytest.mark.parametrize("reason", ["external_outcome_unknown", "result_material_missing"])
@pytest.mark.parametrize("command_type", ["ExpireApproval", "EscalateApproval"])
def test_timer_while_waiting_elsewhere_is_rearmed_not_consumed(reason, command_type):
    run = Run(on_expire="decline_with_feedback")
    _request(run, ttl=60)
    _waiting_elsewhere(run, reason)
    [timer] = run.timers_of(command_type)
    before = set(run.timers)

    # Not consumed: a notice event (a timer must be caused by a persisted
    # event) and the same timer due again 15 minutes later.
    assert run.fire(timer) == ["ApprovalTimerDeferred"]
    [rearmed] = [run.timers[key] for key in set(run.timers) - before]
    assert rearmed.command.command_type == command_type
    assert rearmed.command.command_schema_version == (4 if command_type == "ExpireApproval" else 2)
    assert rearmed.command.payload == {**timer.command.payload, "deferrals": 1}
    assert rearmed.due_at == timer.due_at + timedelta(minutes=15)
    assert rearmed.command.issued_at == rearmed.due_at
    assert rearmed.cancellation_event_types == TERMINAL
    assert run.last("ApprovalTimerDeferred") == {
        "approval_id": str(_approval_id(0)),
        "batch_id": None,
        "command_type": command_type,
        "due_at": rearmed.due_at.isoformat().replace("+00:00", "Z"),
    }
    # The approval is untouched; still waiting, the re-armed timer re-arms again.
    assert [item.approval_id for item in run.state.pending_approvals] == [_approval_id(0)]
    seen = set(run.timers)
    assert run.fire(rearmed) == ["ApprovalTimerDeferred"]
    assert len(run.timers) == len(before) + 2
    # Exponential backoff: the second deferral waits 30 minutes.
    [again] = [run.timers[key] for key in set(run.timers) - seen]
    assert again.command.payload["deferrals"] == 2
    assert again.due_at == rearmed.due_at + timedelta(minutes=30)


def test_rearm_backoff_doubles_and_caps_at_four_hours():
    from app.domain.execution.run import approval_timer_rearm_delay

    assert [approval_timer_rearm_delay(n) for n in range(6)] == [
        timedelta(minutes=15),
        timedelta(minutes=30),
        timedelta(hours=1),
        timedelta(hours=2),
        timedelta(hours=4),
        timedelta(hours=4),
    ]
    assert approval_timer_rearm_delay(1000) == timedelta(hours=4)


def test_timer_versions_before_deferrals_upcast_to_zero():
    aggregate_ = RunAggregate()
    payload = {"approval_id": str(UUID(int=1)), "batch_id": None}
    version, upcast = aggregate_.command_registry.upcast(
        "ExpireApproval", 3, {**payload, "ttl_minutes": None, "extended": False}
    )
    assert (version, upcast["deferrals"]) == (4, 0)
    version, upcast = aggregate_.command_registry.upcast(
        "EscalateApproval", 1, {**payload, "level": "team_owner"}
    )
    assert (version, upcast["deferrals"]) == (2, 0)


def test_expiry_rearmed_while_waiting_applies_on_expire_after_resume():
    run = Run(on_expire="decline_with_feedback")
    _request(run, ttl=60)
    _waiting_elsewhere(run, "effect_reconciliation")
    [expiry] = run.timers_of("ExpireApproval")
    before = set(run.timers)
    assert run.fire(expiry) == ["ApprovalTimerDeferred"]
    [rearmed] = [run.timers[key] for key in set(run.timers) - before]

    # The other wait ends; the approval is decidable again, so the re-armed
    # timer expires it per the frozen on_expire (before: never expired).
    run.apply(_command("ResumeRun", {}))
    assert run.fire(rearmed) == ["ApprovalExpired", "ApprovalDecided"]
    assert run.last("ApprovalDecided")["decision"] == "declined_with_feedback"
    assert run.state.pending_approvals == ()


def test_rearmed_escalation_escalates_after_resume():
    run = Run()
    _request(run, tier="T2", ttl=60)
    _waiting_elsewhere(run, "effect_reconciliation")
    [escalation] = run.timers_of("EscalateApproval")
    before = set(run.timers)
    assert run.fire(escalation) == ["ApprovalTimerDeferred"]
    [rearmed] = [run.timers[key] for key in set(run.timers) - before]
    run.apply(_command("ResumeRun", {}))
    assert run.fire(rearmed) == ["ApprovalEscalated"]


def test_rearm_stops_once_the_approval_is_settled():
    run = Run(on_expire="decline_with_feedback")
    _request(run, ttl=60)
    run.apply(_vote(0, "admin-a"))
    run.apply(_command("WaitRun", {"reason": "external_outcome_unknown"}))
    before = set(run.timers)
    for timer in [run.timers[key] for key in before]:
        assert run.fire(timer) == []
    # A decided approval's timer is inert: nothing re-armed.
    assert set(run.timers) == before


def test_expiry_during_activity_retry_applies_on_expire():
    """WAITING(activity_retry) keeps approvals decidable: the timer acts."""
    activity = UUID("20000000-0000-0000-0000-0000000000a1")
    run = Run(on_expire="decline_with_feedback")
    _request(run, ttl=60)
    run.apply(_command("ResumeRun", {}))
    run.apply(
        _command(
            "RequestActivity",
            {
                "activity_id": str(activity),
                "activity_type": "model.call",
                "timeout_at": (NOW + timedelta(minutes=5)).isoformat(),
                "input_ref": "object://request",
                "input_digest": "a" * 64,
            },
        )
    )
    run.apply(
        _command(
            "FailActivity",
            {"activity_id": str(activity), "generation": 0, "failure_code": "MODEL_TIMEOUT"},
        )
    )
    run.apply(
        _command(
            "RetryActivity",
            {
                "activity_key": "model:1",
                "failed_activity_id": str(activity),
                "attempt": 1,
                "backoff_seconds": 300,
            },
        )
    )
    assert (run.state.status, run.state.wait_reason) == (RunStatus.WAITING, "activity_retry")
    [expiry] = run.timers_of("ExpireApproval")
    assert run.fire(expiry)[:2] == ["ApprovalExpired", "ApprovalDecided"]
    assert run.state.pending_approvals == ()
