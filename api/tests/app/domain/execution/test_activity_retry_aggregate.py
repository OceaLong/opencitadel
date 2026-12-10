"""P3-03: activity-level retry (RetryActivity) on the Run aggregate."""

from datetime import timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest
from pydantic import ValidationError

from app.domain.execution.aggregate import replay
from app.domain.execution.events import StoredEvent
from app.domain.execution.run import (
    InvalidRunTransitionError,
    RunAggregate,
    RunState,
    RunStatus,
)
from tests.app.domain.execution.test_universal_run import (
    NOW,
    RUN_ID,
    command,
    decide_and_replay,
    materialize,
)

aggregate = RunAggregate()
FAILED = UUID("20000000-0000-0000-0000-000000000010")
OTHER = UUID("20000000-0000-0000-0000-000000000011")
KEY = "model:2"


def _request(state: RunState, events: list[StoredEvent], activity_id: UUID) -> RunState:
    return decide_and_replay(
        aggregate,
        events,
        command(
            "RequestActivity",
            state.stream_version,
            {
                "activity_id": str(activity_id),
                "activity_type": "model.call",
                "timeout_at": (NOW + timedelta(minutes=5)).isoformat(),
                "input_ref": "object://request",
                "input_digest": "a" * 64,
            },
        ),
    )


def _failed_run(*, failure_code: str = "MODEL_PROVIDER_UNAVAILABLE"):
    events: list[StoredEvent] = []
    decide_and_replay(
        aggregate,
        events,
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
    )
    state = decide_and_replay(aggregate, events, command("StartRun", 1))
    state = _request(state, events, FAILED)
    state = decide_and_replay(
        aggregate,
        events,
        command(
            "FailActivity",
            state.stream_version,
            {"activity_id": str(FAILED), "generation": 0, "failure_code": failure_code},
        ),
    )
    return state, events


def _retry(state: RunState, *, attempt: int = 1, backoff: int = 10, failed: UUID = FAILED):
    return command(
        "RetryActivity",
        state.stream_version,
        {
            "activity_key": KEY,
            "failed_activity_id": str(failed),
            "attempt": attempt,
            "backoff_seconds": backoff,
        },
    )


def test_p3_retry_activity_parks_run_and_schedules_resume_timer():
    state, events = _failed_run()
    settled_before = state.settled_activities
    decision = aggregate.decide(state, _retry(state))
    assert [event.event_type for event in decision.events] == [
        "ActivityAttemptScheduled",
        "RunWaiting",
    ]
    scheduled = decision.events[0].public_payload
    due_at = NOW + timedelta(seconds=10)
    assert scheduled == {
        "activity_key": KEY,
        "attempt": 1,
        "failed_activity_id": str(FAILED),
        "due_at": "2026-08-24T08:00:10Z",
    }
    assert decision.events[1].public_payload == {"reason": "activity_retry"}
    assert decision.activity_requests == ()
    (timer,) = decision.scheduled_commands
    timer_id = uuid5(NAMESPACE_URL, f"opencitadel:activity-retry:{RUN_ID}:0:{KEY}:1")
    assert timer.timer_id == timer_id
    assert timer.due_at == due_at
    assert timer.command.command_type == "ResumeRun"
    assert timer.command.command_id == timer_id
    assert timer.command.payload == {}
    assert timer.cancellation_event_types == frozenset(
        {"RunResumed", "RunCancelled", "RunCompleted", "RunFailed"}
    )
    assert timer.cancellation_activity_id is None

    materialize(decision.events, events)
    parked = replay(aggregate, events, stream_id=str(RUN_ID)).state
    assert parked.status == RunStatus.WAITING
    assert parked.wait_reason == "activity_retry"
    assert parked.activity_attempts == ((KEY, 1),)
    assert parked.retry_generation == 0
    assert parked.settled_activities == settled_before

    resumed = decide_and_replay(aggregate, events, timer.command)
    assert resumed.status == RunStatus.RUNNING
    assert resumed.wait_reason is None
    assert resumed.activity_attempts == ((KEY, 1),)


def test_p3_retry_activity_requires_running_failed_and_next_attempt():
    state, events = _failed_run()
    with pytest.raises(InvalidRunTransitionError, match="next attempt"):
        aggregate.decide(state, _retry(state, attempt=2))
    with pytest.raises(InvalidRunTransitionError, match="failed Activity"):
        aggregate.decide(state, _retry(state, failed=OTHER))
    parked = decide_and_replay(aggregate, events, _retry(state))
    with pytest.raises(InvalidRunTransitionError, match="running Run"):
        aggregate.decide(parked, _retry(parked, attempt=2))
    resumed = decide_and_replay(aggregate, events, command("ResumeRun", parked.stream_version))
    # The same attempt cannot be scheduled twice; the following one can.
    with pytest.raises(InvalidRunTransitionError, match="next attempt"):
        aggregate.decide(resumed, _retry(resumed))
    assert aggregate.decide(resumed, _retry(resumed, attempt=2)).events


def test_p3_retry_activity_rejects_succeeded_activity():
    state, events = _failed_run()
    state = _request(state, events, OTHER)
    state = decide_and_replay(
        aggregate,
        events,
        command(
            "CompleteActivity",
            state.stream_version,
            {"activity_id": str(OTHER), "generation": 0, "result_ref": "object://r"},
        ),
    )
    with pytest.raises(InvalidRunTransitionError, match="failed Activity"):
        aggregate.decide(state, _retry(state, failed=OTHER))


def test_p3_retry_activity_keeps_in_flight_activities_settling():
    state, events = _failed_run()
    state = _request(state, events, OTHER)
    parked = decide_and_replay(aggregate, events, _retry(state))
    assert parked.status == RunStatus.WAITING
    assert parked.active_activity_ids == (OTHER,)
    settled = decide_and_replay(
        aggregate,
        events,
        command(
            "CompleteActivity",
            parked.stream_version,
            {"activity_id": str(OTHER), "generation": 0, "result_ref": "object://r"},
        ),
    )
    assert settled.status == RunStatus.WAITING
    assert settled.wait_reason == "activity_retry"
    assert (OTHER, "succeeded", 0) in settled.settled_activities


def test_p3_retry_backoff_zero_due_immediately_and_cap_is_300():
    state, _ = _failed_run()
    immediate = aggregate.decide(state, _retry(state, backoff=0))
    assert immediate.scheduled_commands[0].due_at == NOW
    capped = aggregate.decide(state, _retry(state, backoff=300))
    assert capped.scheduled_commands[0].due_at == NOW + timedelta(seconds=300)
    with pytest.raises(ValidationError, match="backoff_seconds"):
        aggregate.decide(state, _retry(state, backoff=301))
    with pytest.raises(ValidationError, match="attempt"):
        aggregate.decide(state, _retry(state, attempt=0))


def test_p3_cancel_while_waiting_for_activity_retry_terminates():
    state, events = _failed_run()
    parked = decide_and_replay(aggregate, events, _retry(state))
    cancelled = decide_and_replay(aggregate, events, command("CancelRun", parked.stream_version))
    assert cancelled.status == RunStatus.CANCELLED
    with pytest.raises(InvalidRunTransitionError):
        aggregate.decide(cancelled, command("ResumeRun", cancelled.stream_version))


def test_p3_run_retried_resets_activity_attempts():
    state, events = _failed_run()
    parked = decide_and_replay(aggregate, events, _retry(state))
    assert parked.activity_attempts == ((KEY, 1),)
    failed = decide_and_replay(
        aggregate,
        events,
        command(
            "FailRun",
            parked.stream_version,
            {"failure_code": "PLANNER_FAILED", "retryable": True},
        ),
    )
    retried = decide_and_replay(aggregate, events, command("RetryRun", failed.stream_version))
    assert retried.retry_generation == 1
    assert retried.activity_attempts == ()


def test_p3_retry_activity_schema_versions_are_pinned():
    assert aggregate.command_registry.latest_version("RetryActivity") == 1
    assert aggregate.event_registry.latest_version("ActivityAttemptScheduled") == 1
    assert "RetryActivity" in aggregate.command_registry.registered_names()
    assert "ActivityAttemptScheduled" in aggregate.event_registry.registered_names()
    # Phase 4 PolicyEvaluated bumped the serializer after phase 3's 11.
    assert RunAggregate.snapshot_serializer_version == 12


def _retry_waiting_with_pending_approvals():
    """A round with two pending approvals whose free call failed and is retrying."""
    from tests.app.domain.execution.test_approval_batch_aggregate import (
        _activity,
        appr,
        declare_round_batch,
        ro,
    )

    state, events = declare_round_batch(
        calls=[appr(0), appr(1), ro(3)], dispatch_now=[False, False, True], approvals=2
    )
    free = _activity(3)
    state = decide_and_replay(
        aggregate,
        events,
        command(
            "FailActivity",
            state.stream_version,
            {"activity_id": str(free), "generation": 0, "failure_code": "ACTIVITY_TIMEOUT"},
        ),
    )
    assert state.status == RunStatus.RUNNING
    state = decide_and_replay(aggregate, events, _retry(state, failed=free))
    assert (state.status, state.wait_reason) == (RunStatus.WAITING, "activity_retry")
    assert len(state.pending_approvals) == 2
    return state, events


def test_p3_approval_decisions_are_recorded_while_waiting_for_activity_retry():
    from tests.app.domain.execution.test_approval_batch_aggregate import (
        _approval,
        _decide,
        _decide_batch,
    )

    state, events = _retry_waiting_with_pending_approvals()
    single = _decide(0, "approved").model_copy(
        update={"expected_stream_version": state.stream_version}
    )
    decision = aggregate.decide(state, single)
    # Recorded, but the retry backoff timer (not the decision) resumes the Run.
    assert [event.event_type for event in decision.events] == ["ApprovalDecided"]
    state = decide_and_replay(aggregate, events, single)
    assert (state.status, state.wait_reason) == (RunStatus.WAITING, "activity_retry")
    assert (_approval(0), "approved", "") in state.approval_decisions

    batch = _decide_batch([(1, "approved")]).model_copy(
        update={"expected_stream_version": state.stream_version}
    )
    assert [event.event_type for event in aggregate.decide(state, batch).events] == [
        "ApprovalDecided"
    ]
    state = decide_and_replay(aggregate, events, batch)
    assert (state.status, state.wait_reason) == (RunStatus.WAITING, "activity_retry")
    assert state.pending_approvals == ()
    resumed = decide_and_replay(aggregate, events, command("ResumeRun", state.stream_version))
    assert resumed.status == RunStatus.RUNNING


def test_p3_rejection_while_waiting_for_activity_retry_cancels_the_run():
    from tests.app.domain.execution.test_approval_batch_aggregate import _decide

    state, events = _retry_waiting_with_pending_approvals()
    rejected = decide_and_replay(
        aggregate,
        events,
        _decide(0, "rejected").model_copy(update={"expected_stream_version": state.stream_version}),
    )
    assert rejected.status == RunStatus.CANCELLED
