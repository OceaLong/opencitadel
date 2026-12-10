"""Model-visible source handles derive only from logical, Run-independent facts."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.execution import activity_types
from app.application.execution.context_handles import ContextHandles, activity_handle
from app.domain.execution.context_models import ContextSourceRef
from app.domain.execution.run import RoundBatchRecord

KINDS = (
    activity_types.RETRIEVAL_SEARCH,
    activity_types.CONTEXT_PREPARE,
    activity_types.MODEL_CALL,
    activity_types.TOOL_CALL,
    activity_types.TOOL_CALL,
    activity_types.CONTEXT_COMPACT,
    activity_types.MODEL_CALL,
)


def run_state(generation):
    """Requested Activities sorted by id (as RunState keeps them); results in order."""
    run = uuid4()
    ids = [uuid4() for _ in KINDS]
    return SimpleNamespace(
        run_id=run,
        retry_generation=generation,
        requested_activities=tuple(
            sorted(
                ((identity, kind, generation) for identity, kind in zip(ids, KINDS, strict=True)),
                key=lambda item: str(item[0]),
            )
        ),
        # Completion order; the second declared call (ids[4]) never settled.
        activity_results=tuple(
            (ids[index], generation, None, None, None) for index in (0, 1, 2, 3, 5, 6)
        ),
        rounds=(
            RoundBatchRecord(
                round_index=0,
                originating_activity_id=ids[2],
                call_order=(ids[3], ids[4]),
                batch_digest="b" * 64,
            ),
        ),
        tool_intent_refreshes=(),
    ), ids


def ref(state, source_id, kind="tool", **extra):
    return ContextSourceRef(
        source_id=source_id,
        scope_key="user:handles",
        run_id=state.run_id,
        kind=kind,
        digest="a" * 64,
        formal_position=extra.pop("formal_position", 0),
        authorization_epoch="1",
        **extra,
    )


@pytest.mark.parametrize("generation", [0, 3])
def test_current_run_sources_are_named_without_any_run_derived_identity(generation):
    state, ids = run_state(generation)
    files = ("file-b", "file-a")
    handles = ContextHandles(state, files=files)
    names = {
        f"platform:{state.run_id}": "platform",
        f"input:{state.run_id}": "task",
        f"activity:{ids[0]}:{generation}": "retrieval:0",
        f"activity:{ids[2]}:{generation}": "model:0",
        f"activity:{ids[6]}:{generation}": "model:1",
        f"activity:{ids[3]}:{generation}": "tool:0.0",
        f"round:{ids[4]}:{generation}": "tool:0.1",
        f"summary:{ids[5]}:{generation}": "summary:0",
        f"reasoning:2:{state.run_id}": "reasoning:2",
        f"collection:{state.run_id}:0007": "history:7",
        f"attachment:{state.run_id}:file-a": "attachment:1",
        f"plan:{'9' * 64}:{state.run_id}": "plan",
    }
    for source_id, expected in names.items():
        assert handles.handle(ref(state, source_id)) == expected
    note = ref(state, f"effects-note:{state.run_id}:41:12", local_sequence=6)
    assert handles.handle(note) == "effects:6"
    table = handles.table([ref(state, source_id) for source_id in names])
    assert {item.handle for item in table} == set(names.values())
    assert all(str(state.run_id) not in item.handle for item in table)


def test_names_follow_rounds_and_completion_order_not_activity_ids():
    first, first_ids = run_state(0)
    second, second_ids = run_state(0)
    for index in (0, 2, 3, 4, 5, 6):
        assert activity_handle(first, first_ids[index], 0) == activity_handle(
            second, second_ids[index], 0
        )
    renewal = uuid4()
    first.requested_activities = (*first.requested_activities, (renewal, "tool.call", 0))
    first.tool_intent_refreshes = (
        SimpleNamespace(
            root_activity_id=first_ids[4], replacement_activity_id=renewal, generation=0
        ),
    )
    assert activity_handle(first, renewal, 0) == "tool:0.1/renewal:0"


def test_earlier_runs_are_named_by_conversation_turn():
    current, _ = run_state(0)
    first, first_ids = run_state(0)
    second, _ = run_state(0)
    handles = ContextHandles(current)
    handles.turn(first.run_id)
    handles.turn(second.run_id)
    handles.turn(first.run_id)
    handles.bind(first)
    descriptor = SimpleNamespace(source_id=f"formal:{uuid4()}", run_id=second.run_id, kind="user")
    assert handles.handle(descriptor) == "turn:1/question"
    assert handles.handle(ref(second, f"input:{second.run_id}", kind="user")) == "turn:1/task"
    answer = ref(first, f"formal:{uuid4()}", kind="assistant", formal_position=9)
    assert handles.handle(answer) == "turn:0/answer"
    assert handles.handle(ref(first, f"activity:{first_ids[3]}:0")) == "turn:0/tool:0.0"
    checkpoint = ref(first, f"checkpoint:{'c' * 64}:{first_ids[5]}")
    assert handles.handle(checkpoint) == "turn:0/checkpoint/summary:0"
    assert handles.handle(ref(first, f"summary:{first_ids[5]}:0")) == "turn:0/summary:0"
    assert handles.handle(ref(first, f"effects:{first.run_id}:30")) == "turn:0/effects"
    assert handles.handle(ref(first, f"plan:{'9' * 64}:{first.run_id}", kind="plan")) == (
        "turn:0/plan"
    )
    # Ledgers of one Run at several versions are ranked, oldest first.
    ledgers = [ref(first, f"effects:{first.run_id}:{version}") for version in (30, 9)]
    assert {item.source_id: item.handle for item in handles.table(ledgers)} == {
        ledgers[0].source_id: "turn:0/effects:1",
        ledgers[1].source_id: "turn:0/effects:0",
    }


@pytest.mark.parametrize(
    "source_id",
    ["activity:not-a-uuid:0", "attachment:{run}:missing", "unknown:x", "activity:{other}:0"],
)
def test_unknown_or_malformed_sources_fail_closed(source_id):
    state, _ = run_state(0)
    value = source_id.format(run=state.run_id, other=uuid4())
    with pytest.raises(ValueError, match="CONTEXT_SOURCE_HANDLE_INVALID"):
        ContextHandles(state).handle(ref(state, value))
    stranger = ref(SimpleNamespace(run_id=uuid4()), f"activity:{uuid4()}:0")
    with pytest.raises(ValueError, match="CONTEXT_SOURCE_HANDLE_INVALID"):
        ContextHandles(state).handle(stranger)


def test_two_sources_with_one_name_are_ambiguous():
    state, ids = run_state(0)
    activity = ref(state, f"activity:{ids[3]}:0")
    placeholder = ref(state, f"round:{ids[3]}:0")
    with pytest.raises(ValueError, match="CONTEXT_SOURCE_IDENTITY_CONFLICT"):
        ContextHandles(state).table([activity, placeholder])


def test_an_unsettled_activity_outside_a_round_has_no_name():
    state, ids = run_state(1)
    retry = (uuid4(), activity_types.MODEL_CALL, 1)
    state.requested_activities = (*state.requested_activities, retry)
    with pytest.raises(ValueError, match="CONTEXT_SOURCE_HANDLE_INVALID"):
        activity_handle(state, retry[0], 1)
    with pytest.raises(ValueError, match="CONTEXT_SOURCE_HANDLE_INVALID"):
        activity_handle(state, ids[2], 2)


def test_a_declined_call_never_requested_is_named_by_its_round():
    state, ids = run_state(0)
    declined = uuid4()
    state.rounds = (
        *state.rounds,
        RoundBatchRecord(
            round_index=1,
            originating_activity_id=ids[6],
            call_order=(declined, ids[4]),
            batch_digest="c" * 64,
        ),
    )
    assert all(item[0] != declined for item in state.requested_activities)
    handles = ContextHandles(state)
    assert handles.handle(ref(state, f"round:{declined}:0")) == "tool:1.0"


def test_a_round_call_routed_as_a_child_run_is_named_by_its_round():
    state, ids = run_state(0)
    child = uuid4()
    state.requested_activities = (
        *state.requested_activities,
        (child, activity_types.CHILD_RUN_START, 0),
    )
    state.rounds = (
        RoundBatchRecord(
            round_index=0,
            originating_activity_id=ids[2],
            call_order=(ids[3], child),
            batch_digest="b" * 64,
        ),
    )
    assert activity_handle(state, child, 0) == "tool:0.1"
    assert ContextHandles(state).handle(ref(state, f"round:{child}:0")) == "tool:0.1"


def test_an_earlier_generation_is_named_relative_to_the_current_one():
    state, ids = run_state(0)
    state.retry_generation = 2
    state.rounds = ()
    # Rounds are reset by a retry: an earlier generation's calls fall back to
    # completion order, prefixed by how many generations ago they ran.
    assert activity_handle(state, ids[3], 0) == "retry-2/tool:0"
    assert activity_handle(state, ids[2], 0) == "retry-2/model:0"


def test_a_re_approved_send_is_named_by_its_call_and_preview_cycle():
    """Decision ⑪: the declared call keeps ``tool:0.1``; re-approved sends add ``/preview:n``."""
    from app.domain.execution.run import ApprovalSupersession

    state, ids = run_state(0)
    declared = ids[4]
    first, second = uuid4(), uuid4()
    approvals = [uuid4() for _ in range(3)]
    state.approval_activities = (
        (approvals[0], declared),
        (approvals[1], first),
        (approvals[2], second),
    )
    state.approval_supersessions = (
        ApprovalSupersession(
            approval_id=approvals[0],
            subject_activity_id=declared,
            changes=1,
            superseded_by=approvals[1],
        ),
        ApprovalSupersession(
            approval_id=approvals[1],
            subject_activity_id=first,
            changes=2,
            superseded_by=approvals[2],
        ),
    )
    assert activity_handle(state, declared, 0) == "tool:0.1"
    assert activity_handle(state, first, 0) == "tool:0.1/preview:1"
    assert activity_handle(state, second, 0) == "tool:0.1/preview:2"
    # Unrelated handles are unchanged.
    assert activity_handle(state, ids[3], 0) == "tool:0.0"
