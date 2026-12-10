"""P3-02: ApprovalBatch aggregate semantics (waiting model A)."""

from datetime import timedelta
from uuid import UUID

import pytest

from app.domain.execution.aggregate import replay
from app.domain.execution.commands import CommandEnvelope
from app.domain.execution.events import StoredEvent
from app.domain.execution.registry import EventPayloads
from app.domain.execution.run import InvalidRunTransitionError, RunAggregate, RunState, RunStatus
from app.domain.execution.tool_contract import ToolApprovalSubject
from tests.app.domain.execution.test_universal_run import (
    NOW,
    RUN_ID,
    command,
    decide_and_replay,
    materialize,
)

aggregate = RunAggregate()
ORIGIN = UUID("50000000-0000-0000-0000-000000000001")
BATCH_ID = UUID("80000000-0000-0000-0000-0000000000b1")
T, F = True, False


def _activity(index: int) -> UUID:
    return UUID(f"60000000-0000-0000-0000-{index:012d}")


def _approval(index: int) -> UUID:
    return UUID(f"a0000000-0000-0000-0000-{index:012d}")


def _subject(index: int) -> ToolApprovalSubject:
    return ToolApprovalSubject(
        invocation_id=UUID(f"70000000-0000-0000-0000-{index:012d}"),
        originating_activity_id=ORIGIN,
        tool_call_id=f"call-{index}",
        tool_name="write_file",
        contract_ref="tool:write_file",
        contract_object_digest="1" * 64,
        contract_digest="2" * 64,
        arguments_digest=f"{index:064x}",
        target_digest="3" * 64,
        scope_digest="4" * 64,
        authorization_epoch="5" * 64,
    )


def _digest(index: int) -> str:
    return _subject(index).digest


def appr(index: int) -> dict:
    return {**ro(index), "requires_approval": True}


def ro(index: int) -> dict:
    return {
        "activity_id": str(_activity(index)),
        "invocation_id": f"70000000-0000-0000-0000-{index:012d}",
        "activity_type": "tool.call",
        "timeout_at": (NOW + timedelta(minutes=5)).isoformat(),
        "input_digest": "a" * 64,
    }


def _run(command_envelope: CommandEnvelope, events: list[StoredEvent]) -> RunState:
    return decide_and_replay(aggregate, events, command_envelope)


def _running() -> tuple[RunState, list[StoredEvent]]:
    events: list[StoredEvent] = []
    _run(
        command(
            "CreateRun",
            0,
            {
                "family": "agent",
                "source_entity_type": "session",
                "source_entity_id": "session-1",
                "parent_run_id": None,
                "semantic_payload": {},
            },
        ),
        events,
    )
    return _run(command("StartRun", 1), events), events


def declare_round_batch(
    *, calls: list[dict], dispatch_now: list[bool], approvals: int
) -> tuple[RunState, list[StoredEvent]]:
    state, events = _running()
    gated = [call for call in calls if call.get("requires_approval")][:approvals]
    payload = {
        "round_index": 1,
        "originating_activity_id": str(ORIGIN),
        "calls": [
            {**call, "dispatch_now": flag} for call, flag in zip(calls, dispatch_now, strict=True)
        ],
        "batch_id": str(BATCH_ID),
        "approvals": [
            {
                "approval_id": str(_approval(index)),
                "subject_activity_id": call["activity_id"],
                "approval_kind": "tool_effect",
                "risk_summary": "writes a file",
                "subject_label": "write_file",
                "subject": _subject(index).model_dump(mode="json"),
                "subject_digest": _digest(index),
            }
            for index, call in enumerate(gated)
        ],
    }
    state = _run(command("DeclareRoundBatch", state.stream_version, payload), events)
    return state, events


def after(base: tuple[RunState, list[StoredEvent]], *commands: CommandEnvelope) -> RunState:
    state, events = base
    for item in commands:
        state = _run(
            item.model_copy(update={"expected_stream_version": state.stream_version}), events
        )
    return state


def _settle(base: tuple[RunState, list[StoredEvent]]) -> tuple[RunState, list[StoredEvent]]:
    """Complete every dispatched Activity so only approvals remain."""
    state, events = base
    for activity_id in state.active_activity_ids:
        state = _run(
            command(
                "CompleteActivity",
                state.stream_version,
                {"activity_id": str(activity_id), "generation": 0, "result_ref": None},
            ),
            events,
        )
    return state, events


def _decide(index: int, decision: str, **extra) -> CommandEnvelope:
    envelope = command(
        "DecideApproval",
        0,
        {
            "approval_id": str(_approval(index)),
            "decision": decision,
            "expected_subject_digest": _digest(index),
            "actor_user_id": "u",
            **extra,
        },
    )
    return envelope.model_copy(update={"command_schema_version": 3})


def _decide_batch(items: list[tuple[int, str]], **overrides) -> CommandEnvelope:
    return command(
        "DecideApprovalBatch",
        0,
        {
            "batch_id": str(BATCH_ID),
            "actor_user_id": "u",
            "decisions": [
                {
                    "approval_id": str(_approval(index)),
                    "expected_subject_digest": _digest(index),
                    "decision": decision,
                    "feedback": "fb" if decision == "declined_with_feedback" else "",
                }
                for index, decision in items
            ],
            **overrides,
        },
    )


def _expire_batch() -> CommandEnvelope:
    envelope = command(
        "ExpireApproval", 0, {"approval_id": str(BATCH_ID), "batch_id": str(BATCH_ID)}
    )
    return envelope.model_copy(update={"command_schema_version": 2})


FIVE = {
    "calls": [appr(0), appr(1), appr(2), ro(3), ro(4)],
    "dispatch_now": [F, F, F, T, T],
    "approvals": 3,
}


def test_p3_a04_approval_batch_keeps_run_running_while_other_activities_active():
    state = after(declare_round_batch(**FIVE))
    assert state.status == RunStatus.RUNNING
    assert len(state.pending_approvals) == 3
    assert len(state.active_activity_ids) == 2


def test_p3_a04b_wait_run_approval_then_any_decision_resumes():
    state_all_settled_but_approvals = _settle(declare_round_batch(**FIVE))
    waiting = after(state_all_settled_but_approvals, command("WaitRun", 1, {"reason": "approval"}))
    assert (waiting.status, waiting.wait_reason) == (RunStatus.WAITING, "approval")
    _, events = state_all_settled_but_approvals
    resumed = after((waiting, events), _decide(0, "approved"))
    assert resumed.status == RunStatus.RUNNING
    assert len(resumed.pending_approvals) == 2
    assert [e.event_type for e in events[-2:]] == ["ApprovalDecided", "RunResumed"]
    assert events[-2].event_schema_version == 3
    assert events[-2].public_payload["batch_id"] is None


def test_p3_decide_approval_while_running_does_not_resume():
    base = declare_round_batch(**FIVE)
    state = after(base, _decide(1, "approved", batch_id=str(BATCH_ID)))
    _, events = base
    assert state.status == RunStatus.RUNNING
    assert events[-1].event_type == "ApprovalDecided"
    assert events[-1].public_payload["batch_id"] == str(BATCH_ID)
    assert [p.approval_id for p in state.pending_approvals] == [_approval(0), _approval(2)]


def test_p3_declined_with_feedback_records_decision_without_cancelling():
    base = declare_round_batch(**FIVE)
    state = after(base, _decide(0, "declined_with_feedback", feedback="use another path"))
    _, events = base
    assert state.status == RunStatus.RUNNING
    assert len(state.active_activity_ids) == 2
    assert (_approval(0), "declined_with_feedback", "use another path") in state.approval_decisions
    assert events[-1].event_type == "ApprovalDecided"
    assert not any(e.event_type in {"RunCancelled", "ActivityCancelled"} for e in events)


def test_p3_declined_with_feedback_resumes_a_waiting_run():
    settled = _settle(declare_round_batch(**FIVE))
    waiting = after(settled, command("WaitRun", 0, {"reason": "approval"}))
    resumed = after((waiting, settled[1]), _decide(2, "declined_with_feedback", feedback="no"))
    assert resumed.status == RunStatus.RUNNING
    assert settled[1][-1].event_type == "RunResumed"


def test_p3_rejected_cancels_run_and_active_activities():
    base = declare_round_batch(**FIVE)
    state = after(base, _decide(0, "rejected"))
    _, events = base
    assert state.status == RunStatus.CANCELLED
    assert state.pending_approvals == ()
    assert [e.event_type for e in events[-4:]] == [
        "ApprovalDecided",
        "ActivityCancelled",
        "ActivityCancelled",
        "RunCancelled",
    ]
    assert events[-1].public_payload == {"reason": "approval_rejected"}


def test_p3_decide_approval_rejects_changed_subject_and_unknown_approval():
    state, _ = declare_round_batch(**FIVE)
    stale = _decide(0, "approved", expected_subject_digest="f" * 64)
    with pytest.raises(InvalidRunTransitionError, match="approval subject changed"):
        aggregate.decide(state, stale.model_copy(update={"expected_stream_version": None}))
    unknown = _decide(9, "approved")
    with pytest.raises(InvalidRunTransitionError, match="approval is not pending"):
        aggregate.decide(state, unknown.model_copy(update={"expected_stream_version": None}))
    wrong_batch = _decide(0, "approved", batch_id=str(UUID(int=77)))
    with pytest.raises(InvalidRunTransitionError, match="another approval batch"):
        aggregate.decide(state, wrong_batch.model_copy(update={"expected_stream_version": None}))


def test_p3_decide_approval_rejected_outside_running_or_approval_wait():
    state, _ = declare_round_batch(**FIVE)
    other_wait = state.model_copy(update={"status": RunStatus.WAITING, "wait_reason": "retry"})
    with pytest.raises(InvalidRunTransitionError, match="approval is not pending"):
        aggregate.decide(
            other_wait, _decide(0, "approved").model_copy(update={"expected_stream_version": None})
        )


def test_p3_decide_approval_batch_records_every_decision_atomically():
    settled = _settle(declare_round_batch(**FIVE))
    waiting = after(settled, command("WaitRun", 0, {"reason": "approval"}))
    events = settled[1]
    before = len(events)
    state = after(
        (waiting, events),
        _decide_batch([(0, "approved"), (1, "declined_with_feedback"), (2, "approved")]),
    )
    assert state.status == RunStatus.RUNNING
    assert state.pending_approvals == ()
    emitted = events[before:]
    assert [e.event_type for e in emitted] == [
        "ApprovalDecided",
        "ApprovalDecided",
        "ApprovalDecided",
        "RunResumed",
    ]
    assert {e.public_payload["batch_id"] for e in emitted[:3]} == {str(BATCH_ID)}
    assert (_approval(1), "declined_with_feedback", "fb") in state.approval_decisions


def test_p3_decide_approval_batch_partial_while_running_keeps_running():
    base = declare_round_batch(**FIVE)
    state = after(base, _decide_batch([(0, "approved")]))
    assert state.status == RunStatus.RUNNING
    assert [p.approval_id for p in state.pending_approvals] == [_approval(1), _approval(2)]
    assert base[1][-1].event_type == "ApprovalDecided"


def test_p3_decide_approval_batch_with_rejection_cancels():
    base = declare_round_batch(**FIVE)
    state = after(base, _decide_batch([(0, "approved"), (1, "rejected")]))
    assert state.status == RunStatus.CANCELLED
    assert [e.event_type for e in base[1][-5:]] == [
        "ApprovalDecided",
        "ApprovalDecided",
        "ActivityCancelled",
        "ActivityCancelled",
        "RunCancelled",
    ]


def test_p3_decide_approval_batch_any_digest_mismatch_rejects_whole_batch():
    state, _ = declare_round_batch(**FIVE)
    envelope = _decide_batch([(0, "approved"), (1, "approved")])
    decisions = list(envelope.payload["decisions"])
    decisions[1] = {**decisions[1], "expected_subject_digest": "f" * 64}
    stale = envelope.model_copy(
        update={
            "payload": {**envelope.payload, "decisions": decisions},
            "expected_stream_version": None,
        }
    )
    with pytest.raises(InvalidRunTransitionError, match="approval subject changed"):
        aggregate.decide(state, stale)


def test_p3_decide_approval_batch_rejects_foreign_or_repeated_items():
    state, _ = declare_round_batch(**FIVE)
    repeated = _decide_batch([(0, "approved"), (0, "approved")]).model_copy(
        update={"expected_stream_version": None}
    )
    with pytest.raises(InvalidRunTransitionError, match="repeats"):
        aggregate.decide(state, repeated)
    foreign = _decide_batch([(0, "approved")], batch_id=str(UUID(int=77))).model_copy(
        update={"expected_stream_version": None}
    )
    with pytest.raises(InvalidRunTransitionError, match="another approval batch"):
        aggregate.decide(state, foreign)


def test_p3_decide_approval_batch_payload_bounds():
    state, _ = declare_round_batch(**FIVE)
    empty = _decide_batch([]).model_copy(update={"expected_stream_version": None})
    with pytest.raises(ValueError, match="at least 1"):
        aggregate.decide(state, empty)


def test_p3_batch_expiry_expires_all_pending_and_cancels():
    base = declare_round_batch(**FIVE)
    state, events = base
    state = after(base, _decide(0, "approved"))
    before = len(events)
    expired = after((state, events), _expire_batch())
    emitted = events[before:]
    assert [e.event_type for e in emitted] == [
        "ApprovalExpired",
        "ApprovalExpired",
        "ApprovalBatchExpired",
        "ActivityCancelled",
        "ActivityCancelled",
        "RunCancelled",
    ]
    assert [e.public_payload["approval_id"] for e in emitted[:2]] == [
        str(_approval(1)),
        str(_approval(2)),
    ]
    assert emitted[2].public_payload == {
        "batch_id": str(BATCH_ID),
        "approval_ids": [str(_approval(1)), str(_approval(2))],
    }
    assert emitted[-1].public_payload == {"reason": "approval_expired"}
    assert expired.status == RunStatus.CANCELLED
    assert expired.pending_approvals == ()
    decisions = {aid: dec for aid, dec, _ in expired.approval_decisions}
    assert decisions == {
        _approval(0): "approved",
        _approval(1): "expired",
        _approval(2): "expired",
    }


def test_p3_batch_expiry_is_a_noop_when_batch_has_no_pending_items():
    base = declare_round_batch(**FIVE)
    state = after(base, _decide_batch([(0, "approved"), (1, "approved"), (2, "approved")]))
    assert state.status == RunStatus.RUNNING
    late = aggregate.decide(
        state, _expire_batch().model_copy(update={"expected_stream_version": None})
    )
    assert late.events == ()


def test_p3_v2_single_approval_without_active_still_enters_waiting():
    state, events = _running()
    decision = aggregate.decide(
        state,
        command(
            "RequestApproval",
            state.stream_version,
            {
                "approval_id": str(_approval(5)),
                "subject_activity_id": str(_activity(5)),
                "approval_kind": "tool_effect",
                "risk_summary": "Write to an external system",
                "subject_label": "write_external",
            },
        ),
    )
    materialize(decision.events, events)
    waiting = replay(aggregate, events, stream_id=str(RUN_ID)).state
    assert (waiting.status, waiting.wait_reason) == (RunStatus.WAITING, "approval")
    assert [p.approval_id for p in waiting.pending_approvals] == [_approval(5)]


def test_p3_single_approval_with_active_activities_keeps_running():
    state, events = _running()
    state = _run(
        command("RequestActivity", state.stream_version, ro(3)).model_copy(
            update={"command_schema_version": 5}
        ),
        events,
    )
    assert state.active_activity_ids
    state = _run(
        command(
            "RequestApproval",
            state.stream_version,
            {
                "approval_id": str(_approval(6)),
                "subject_activity_id": str(_activity(6)),
                "approval_kind": "tool_effect",
                "risk_summary": "Write to an external system",
                "subject_label": "write_external",
            },
        ),
        events,
    )
    assert state.status == RunStatus.RUNNING
    assert [p.approval_id for p in state.pending_approvals] == [_approval(6)]
    # A single (non-batch) expiry drains the active Activity before cancelling.
    expired = _run(
        command("ExpireApproval", state.stream_version, {"approval_id": str(_approval(6))}),
        events,
    )
    assert expired.status == RunStatus.CANCELLED
    assert [e.event_type for e in events[-3:]] == [
        "ApprovalExpired",
        "ActivityCancelled",
        "RunCancelled",
    ]


def _single_approval(index: int) -> dict:
    return {
        "approval_id": str(_approval(index)),
        "subject_activity_id": str(_activity(index)),
        "approval_kind": "tool_effect",
        "risk_summary": "r",
        "subject_label": "s",
    }


def _running_with_active() -> tuple[RunState, list[StoredEvent]]:
    state, events = _running()
    state = _run(
        command("RequestActivity", state.stream_version, ro(3)).model_copy(
            update={"command_schema_version": 5}
        ),
        events,
    )
    return state, events


def test_p3_request_approval_requires_running_run():
    state, events = _running_with_active()
    state = _run(command("RequestApproval", state.stream_version, _single_approval(8)), events)
    waiting = _run(command("WaitRun", state.stream_version, {"reason": "approval"}), events)
    assert (waiting.status, waiting.wait_reason) == (RunStatus.WAITING, "approval")
    with pytest.raises(InvalidRunTransitionError, match="approval requires a running Run"):
        aggregate.decide(
            waiting,
            command("RequestApproval", waiting.stream_version, _single_approval(7)),
        )


def test_p3_wait_run_approval_requires_a_pending_approval():
    state, _ = _running()
    with pytest.raises(InvalidRunTransitionError, match="requires a pending approval"):
        aggregate.decide(state, command("WaitRun", state.stream_version, {"reason": "approval"}))
    other = aggregate.decide(state, command("WaitRun", state.stream_version, {"reason": "input"}))
    assert [e.event_type for e in other.events] == ["RunWaiting"]


def test_p3_deciding_one_single_approval_keeps_the_other_timer_armed():
    state, events = _running_with_active()
    timers = {}
    for index in (0, 1):
        decision = aggregate.decide(
            state, command("RequestApproval", state.stream_version, _single_approval(index))
        )
        # Phase 4 escalation timers ride along; this test is about expiry.
        timers[index] = next(
            item
            for item in decision.scheduled_commands
            if item.command.command_type == "ExpireApproval"
        )
        materialize(decision.events, events)
        state = replay(aggregate, events, stream_id=str(RUN_ID)).state
    assert state.status == RunStatus.RUNNING
    for timer in timers.values():
        assert timer.cancellation_event_types == frozenset(
            {"RunCompleted", "RunFailed", "RunCancelled"}
        )
    decided = aggregate.decide(
        state,
        _decide(0, "approved", expected_subject_digest=None).model_copy(
            update={"expected_stream_version": state.stream_version}
        ),
    )
    assert [e.event_type for e in decided.events] == ["ApprovalDecided"]
    # Deciding A emits nothing that cancels B's timer.
    assert not {e.event_type for e in decided.events} & timers[1].cancellation_event_types
    materialize(decided.events, events)
    state = replay(aggregate, events, stream_id=str(RUN_ID)).state
    # A's late timer is a no-op; B's timer still expires B.
    assert aggregate.decide(state, timers[0].command).events == ()
    expired = _run(timers[1].command, events)
    assert [e.event_type for e in events[-3:]] == [
        "ApprovalExpired",
        "ActivityCancelled",
        "RunCancelled",
    ]
    assert events[-3].public_payload == {"approval_id": str(_approval(1))}
    assert expired.status == RunStatus.CANCELLED
    decisions = {aid: dec for aid, dec, _ in expired.approval_decisions}
    assert decisions == {_approval(0): "approved", _approval(1): "expired"}


def test_p3_cancel_run_clears_pending_approvals():
    base = declare_round_batch(**FIVE)
    state = after(base, command("CancelRun", 0))
    assert state.status == RunStatus.CANCELLED
    assert state.pending_approvals == ()


def test_p3_decide_approval_v2_upcasts_to_v3_without_batch():
    latest, payload = aggregate.command_registry.upcast(
        "DecideApproval",
        2,
        {
            "approval_id": str(UUID(int=1)),
            "decision": "approved",
            "actor_user_id": "u",
            "feedback": "",
            "expected_subject_digest": None,
        },
    )
    # v3 added batch_id; phase 4 appended v4 (quorum revoked_approvers).
    assert latest == 4
    assert payload["batch_id"] is None
    assert list(payload["revoked_approvers"]) == []
    event_latest, upgraded = aggregate.event_registry.upcast(
        "ApprovalDecided",
        2,
        EventPayloads(
            public={
                "approval_id": str(UUID(int=1)),
                "decision": "rejected",
                "actor_user_id": "u",
                "feedback": "",
                "expected_subject_digest": None,
            },
            internal={},
        ),
    )
    assert event_latest == 3
    assert upgraded.public["batch_id"] is None
    assert aggregate.event_registry.latest_version("ApprovalBatchExpired") == 1
    # Phase 4 appended DecideApprovalBatch v2 (quorum revoked_approvers).
    assert aggregate.command_registry.latest_version("DecideApprovalBatch") == 2
