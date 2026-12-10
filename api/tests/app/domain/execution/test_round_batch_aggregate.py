"""P3-01: DeclareRoundBatch aggregate command and ActivityRequested v5."""

import hashlib
from datetime import timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest

from app.domain.execution.aggregate import replay
from app.domain.execution.commands import CommandEnvelope
from app.domain.execution.events import StoredEvent
from app.domain.execution.registry import EventPayloads
from app.domain.execution.run import (
    InvalidRunTransitionError,
    RoundBatchRecord,
    RunAggregate,
    RunState,
    RunStatus,
)
from app.domain.execution.serialization import canonical_json_bytes
from tests.app.domain.execution.test_universal_run import (
    NOW,
    RUN_ID,
    command,
    decide_and_replay,
    materialize,
)

aggregate = RunAggregate()
ORIGIN = UUID("50000000-0000-0000-0000-000000000001")


def _running(events: list[StoredEvent] | None = None) -> tuple[RunState, list[StoredEvent]]:
    events = [] if events is None else events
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
    return state, events


def _call(index: int, **extra) -> dict:
    return {
        "activity_id": str(UUID(f"60000000-0000-0000-0000-{index:012d}")),
        "invocation_id": str(UUID(f"70000000-0000-0000-0000-{index:012d}")),
        "activity_type": "tool.call",
        "timeout_at": (NOW + timedelta(minutes=5)).isoformat(),
        "input_digest": "a" * 64,
        **extra,
    }


def _batch(calls: list[dict], dispatch_now: list[bool], **extra) -> dict:
    return {
        "round_index": 1,
        "originating_activity_id": str(ORIGIN),
        "calls": [
            {**call, "dispatch_now": flag} for call, flag in zip(calls, dispatch_now, strict=True)
        ],
        **extra,
    }


def _v(state: RunState, command_type: str, payload: dict, version: int) -> CommandEnvelope:
    envelope = command(command_type, state.stream_version, payload)
    return envelope.model_copy(update={"command_schema_version": version})


def test_p3_declare_round_batch_is_atomic_and_digest_follows_declaration_order():
    running_state, _ = _running()
    c0, c1, c2 = _call(0), _call(1), _call(2)
    decision = aggregate.decide(
        running_state,
        command(
            "DeclareRoundBatch",
            running_state.stream_version,
            _batch([c0, c1, c2], [True, True, False]),
        ),
    )
    types = [e.event_type for e in decision.events]
    assert types == ["RoundBatchDeclared", "ActivityRequested", "ActivityRequested"]
    assert decision.events[0].public_payload["call_order"] == [
        c0["activity_id"],
        c1["activity_id"],
        c2["activity_id"],
    ]
    expected = hashlib.sha256(
        canonical_json_bytes([c0["invocation_id"], c1["invocation_id"], c2["invocation_id"]])
    ).hexdigest()
    assert decision.events[0].public_payload["batch_digest"] == expected
    assert len(decision.activity_requests) == 2
    assert len(decision.scheduled_commands) == 2
    requested = decision.events[1].public_payload
    assert requested["round_index"] == 1
    assert requested["attempt"] == 0
    assert "dispatch_now" not in requested
    assert "requires_approval" not in requested


def test_p3_round_batch_is_replayed_into_rounds():
    state, events = _running()
    c0, c1 = _call(0), _call(1)
    decision = aggregate.decide(
        state, command("DeclareRoundBatch", state.stream_version, _batch([c0, c1], [True, False]))
    )
    materialize(decision.events, events)
    replayed = replay(aggregate, events, stream_id=str(RUN_ID)).state
    assert replayed.rounds == (
        RoundBatchRecord(
            round_index=1,
            originating_activity_id=ORIGIN,
            call_order=(UUID(c0["activity_id"]), UUID(c1["activity_id"])),
            batch_digest=decision.events[0].public_payload["batch_digest"],
        ),
    )
    assert replayed.active_activity_ids == (UUID(c0["activity_id"]),)


def test_p3_round_batch_digest_falls_back_to_activity_id_without_invocation():
    state, _ = _running()
    c0 = {**_call(0), "invocation_id": None}
    decision = aggregate.decide(
        state, command("DeclareRoundBatch", state.stream_version, _batch([c0], [False]))
    )
    assert [e.event_type for e in decision.events] == ["RoundBatchDeclared"]
    assert decision.events[0].public_payload["batch_digest"] == (
        hashlib.sha256(canonical_json_bytes([c0["activity_id"]])).hexdigest()
    )


def test_p3_round_batch_rejects_duplicate_round_index():
    state, events = _running()
    decision = aggregate.decide(
        state, command("DeclareRoundBatch", state.stream_version, _batch([_call(0)], [True]))
    )
    materialize(decision.events, events)
    state = replay(aggregate, events, stream_id=str(RUN_ID)).state
    with pytest.raises(InvalidRunTransitionError):
        aggregate.decide(
            state,
            command("DeclareRoundBatch", state.stream_version, _batch([_call(1)], [True])),
        )


def test_p3_round_batch_requires_running_run():
    events: list[StoredEvent] = []
    state = decide_and_replay(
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
    assert state.status == RunStatus.QUEUED
    with pytest.raises(InvalidRunTransitionError):
        aggregate.decide(
            state,
            command("DeclareRoundBatch", state.stream_version, _batch([_call(0)], [True])),
        )


def test_p3_round_batch_rejects_duplicate_call_identity():
    state, _ = _running()
    with pytest.raises(InvalidRunTransitionError):
        aggregate.decide(
            state,
            command(
                "DeclareRoundBatch",
                state.stream_version,
                _batch([_call(0), _call(0)], [True, False]),
            ),
        )


def test_p3_round_batch_rejects_more_than_sixteen_calls():
    state, _ = _running()
    calls = [_call(index) for index in range(17)]
    with pytest.raises(ValueError, match="at most 16"):
        aggregate.decide(
            state,
            command("DeclareRoundBatch", state.stream_version, _batch(calls, [False] * len(calls))),
        )


def test_p3_round_batch_with_approvals_emits_batch_request_and_batch_timer_without_waiting():
    state, events = _running()
    c0, c1 = _call(0), _call(1, requires_approval=True)
    batch_id = UUID("80000000-0000-0000-0000-000000000001")
    approval_id = UUID("80000000-0000-0000-0000-000000000002")
    payload = _batch(
        [c0, c1],
        [True, False],
        batch_id=str(batch_id),
        ttl_minutes=30,
        approvals=[
            {
                "approval_id": str(approval_id),
                "subject_activity_id": c1["activity_id"],
                "approval_kind": "tool_call",
                "risk_summary": "writes a file",
                "subject_label": "write_file",
            }
        ],
    )
    decision = aggregate.decide(state, command("DeclareRoundBatch", state.stream_version, payload))
    assert [e.event_type for e in decision.events] == [
        "RoundBatchDeclared",
        "ActivityRequested",
        "ApprovalBatchRequested",
    ]
    requested = decision.events[2].public_payload
    assert requested["batch_id"] == str(batch_id)
    assert requested["batch_digest"] == decision.events[0].public_payload["batch_digest"]
    assert [item["approval_id"] for item in requested["subjects"]] == [str(approval_id)]
    timer = next(
        item
        for item in decision.scheduled_commands
        if item.command.command_type == "ExpireApproval"
    )
    expected_timer = uuid5(NAMESPACE_URL, f"opencitadel:approval-batch-timeout:{batch_id}")
    assert timer.timer_id == expected_timer
    assert timer.due_at == NOW + timedelta(minutes=30)
    assert timer.command.command_type == "ExpireApproval"
    assert timer.command.command_schema_version == 3
    assert timer.command.payload == {
        "approval_id": str(batch_id),
        "batch_id": str(batch_id),
        "ttl_minutes": 30,
        "extended": False,
    }

    materialize(decision.events, events)
    replayed = replay(aggregate, events, stream_id=str(RUN_ID)).state
    # Waiting model A: a batch approval request never moves the Run to WAITING.
    assert replayed.status == RunStatus.RUNNING
    assert [(p.approval_id, p.batch_id) for p in replayed.pending_approvals] == [
        (approval_id, batch_id)
    ]


def test_p3_round_batch_derives_batch_id_from_run_generation_and_round():
    state, _ = _running()
    c0 = _call(0, requires_approval=True)
    payload = _batch(
        [c0],
        [False],
        approvals=[
            {
                "approval_id": str(UUID("80000000-0000-0000-0000-000000000003")),
                "subject_activity_id": c0["activity_id"],
                "approval_kind": "tool_call",
                "risk_summary": "writes a file",
                "subject_label": "write_file",
            }
        ],
    )
    decision = aggregate.decide(state, command("DeclareRoundBatch", state.stream_version, payload))
    expected = uuid5(
        NAMESPACE_URL,
        f"opencitadel:approval-batch:{RUN_ID}:{state.retry_generation}:1",
    )
    assert decision.events[-1].public_payload["batch_id"] == str(expected)
    assert decision.scheduled_commands[-1].command.payload["batch_id"] == str(expected)


def test_p3_round_batch_rejects_dispatching_a_call_that_requires_approval():
    state, _ = _running()
    with pytest.raises(InvalidRunTransitionError):
        aggregate.decide(
            state,
            command(
                "DeclareRoundBatch",
                state.stream_version,
                _batch([_call(0, requires_approval=True)], [True]),
            ),
        )


def test_p3_request_activity_allowed_with_active_activities():
    state, events = _running()
    first = aggregate.decide(state, _v(state, "RequestActivity", _call(0), 5))
    materialize(first.events, events)
    state = replay(aggregate, events, stream_id=str(RUN_ID)).state
    assert state.active_activity_ids
    second = aggregate.decide(state, _v(state, "RequestActivity", _call(1), 5))
    assert [e.event_type for e in second.events] == ["ActivityRequested"]


def test_p3_request_activity_v5_carries_attempt_round_and_group():
    state, _ = _running()
    decision = aggregate.decide(
        state,
        _v(
            state,
            "RequestActivity",
            _call(0, attempt=2, round_index=3, concurrency_group="filesystem"),
            5,
        ),
    )
    event = decision.events[0]
    assert event.event_schema_version == 5
    assert event.public_payload["attempt"] == 2
    assert event.public_payload["round_index"] == 3
    assert event.public_payload["concurrency_group"] == "filesystem"


def test_p3_activity_requested_v4_upcasts_to_v5_defaults():
    latest, upgraded = aggregate.event_registry.upcast(
        "ActivityRequested",
        4,
        EventPayloads(
            public={
                "activity_id": str(UUID(int=2)),
                "activity_type": "tool.call",
                "timeout_at": NOW.isoformat(),
                "input_ref": None,
                "input_digest": "digest",
                "public_data": {},
                "parent_activity_id": None,
                "invocation_id": None,
                "subject_digest": None,
                "handler_version": None,
                "definition_digest": None,
                "generation": 0,
            },
            internal={"input_payload": {}},
        ),
    )
    assert latest == 5
    assert upgraded.public["attempt"] == 0
    assert upgraded.public["round_index"] is None
    assert upgraded.public["concurrency_group"] is None
    command_latest, command_payload = aggregate.command_registry.upcast(
        "RequestActivity", 4, {**_call(0), "handler_version": None, "definition_digest": None}
    )
    assert command_latest == 5
    assert command_payload["attempt"] == 0
    assert command_payload["round_index"] is None
    assert command_payload["concurrency_group"] is None


def test_p3_expire_approval_v1_upcasts_without_batch():
    latest, payload = aggregate.command_registry.upcast(
        "ExpireApproval", 1, {"approval_id": str(UUID(int=9))}
    )
    # Phase 4 appended ExpireApproval v3 (on_expire extension fields); the
    # P3 final review v4 (deferrals).
    assert latest == 4
    assert payload["batch_id"] is None


DIGEST = "d" * 64
APPROVAL_A = UUID("90000000-0000-0000-0000-000000000001")
APPROVAL_B = UUID("90000000-0000-0000-0000-000000000002")
ORIGINAL_ACTIVITY = UUID("90000000-0000-0000-0000-000000000003")


def _with_approvals(state: RunState, subjects: list[UUID], decisions: list[tuple]) -> RunState:
    return state.model_copy(
        update={
            "approval_subjects": tuple(
                (approval_id, ORIGINAL_ACTIVITY, DIGEST) for approval_id in subjects
            ),
            "approval_decisions": tuple(decisions),
        }
    )


def _retry_call() -> dict:
    # A retry attempt carries a fresh Activity identity, never ORIGINAL_ACTIVITY.
    return _call(5, attempt=1, subject_digest=DIGEST)


def test_p3_retry_attempt_with_requested_but_unapproved_digest_is_rejected():
    state, _ = _running()
    state = _with_approvals(state, [APPROVAL_A], [])
    with pytest.raises(InvalidRunTransitionError, match="approved subject"):
        aggregate.decide(state, _v(state, "RequestActivity", _retry_call(), 5))


def test_p3_retry_attempt_reuses_approved_digest_under_new_identity():
    state, _ = _running()
    state = _with_approvals(state, [APPROVAL_A], [(APPROVAL_A, "approved", "")])
    decision = aggregate.decide(state, _v(state, "RequestActivity", _retry_call(), 5))
    assert [e.event_type for e in decision.events] == ["ActivityRequested"]


def test_p3_retry_attempt_accepts_digest_approved_after_an_earlier_rejection():
    state, _ = _running()
    state = _with_approvals(
        state,
        [APPROVAL_A, APPROVAL_B],
        [(APPROVAL_A, "rejected", ""), (APPROVAL_B, "approved", "")],
    )
    decision = aggregate.decide(state, _v(state, "RequestActivity", _retry_call(), 5))
    assert [e.event_type for e in decision.events] == ["ActivityRequested"]


def test_p3_retry_attempt_with_never_requested_digest_is_rejected():
    state, _ = _running()
    # Approvals exist for another subject only; the retry names a brand-new digest.
    state = state.model_copy(
        update={
            "approval_subjects": ((APPROVAL_A, ORIGINAL_ACTIVITY, "e" * 64),),
            "approval_decisions": ((APPROVAL_A, "approved", ""),),
        }
    )
    with pytest.raises(InvalidRunTransitionError, match="approved subject"):
        aggregate.decide(state, _v(state, "RequestActivity", _retry_call(), 5))
    # Without any approval history at all the unreviewed subject is refused too.
    state, _ = _running()
    with pytest.raises(InvalidRunTransitionError, match="approved subject"):
        aggregate.decide(state, _v(state, "RequestActivity", _retry_call(), 5))


def test_p3_retry_attempt_of_an_ungated_call_repeats_its_executed_digest():
    state, _ = _running()
    state = state.model_copy(update={"activity_subjects": ((ORIGINAL_ACTIVITY, 0, DIGEST),)})
    decision = aggregate.decide(state, _v(state, "RequestActivity", _retry_call(), 5))
    assert [e.event_type for e in decision.events] == ["ActivityRequested"]


def test_p3_run_retried_resets_rounds_so_new_generation_restarts_at_round_zero():
    state, events = _running()
    first = _batch([_call(0)], [False], round_index=0)
    decision = aggregate.decide(state, command("DeclareRoundBatch", state.stream_version, first))
    materialize(decision.events, events)
    state = replay(aggregate, events, stream_id=str(RUN_ID)).state
    state = decide_and_replay(
        aggregate,
        events,
        command(
            "FailRun",
            state.stream_version,
            {"failure_code": "PROVIDER_TIMEOUT", "retryable": True},
        ),
    )
    state = decide_and_replay(aggregate, events, command("RetryRun", state.stream_version))
    assert state.retry_generation == 1
    assert state.rounds == ()
    state = decide_and_replay(aggregate, events, command("StartRun", state.stream_version))

    second = _batch([_call(1)], [False], round_index=0)
    decision = aggregate.decide(state, command("DeclareRoundBatch", state.stream_version, second))
    materialize(decision.events, events)
    state = replay(aggregate, events, stream_id=str(RUN_ID)).state
    assert [(item.round_index, item.call_order) for item in state.rounds] == [
        (0, (UUID(_call(1)["activity_id"]),))
    ]
