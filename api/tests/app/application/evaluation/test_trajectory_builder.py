"""Trajectory/cassette derivation rules over formal events and physical receipts."""

from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest

from app.application.evaluation.trajectory_builder import build_cassette, build_trajectory
from app.domain.evaluation.configuration import digest

DIGEST = "b" * 64


def _activity(run_id, key, attempt=0):
    name = f"opencitadel:{run_id}:activity:0:{key}"
    return uuid5(NAMESPACE_URL, name if not attempt else f"{name}:attempt:{attempt}")


class _Stream:
    def __init__(self):
        self.events, self.version = [], 0

    def add(self, event_type, **payload):
        self.version += 1
        self.events.append(
            {"stream_version": self.version, "event_type": event_type, "payload": payload}
        )

    def split(self):
        approvals = [e for e in self.events if e["event_type"].startswith("Approval")]
        return [e for e in self.events if e not in approvals], approvals


def _request(stream, activity_id, kind, **extra):
    stream.add(
        "ActivityRequested",
        activity_id=str(activity_id),
        activity_type=kind,
        generation=0,
        **extra,
    )


def _dispatch(activity_id, ordinal, identity, *, claim=1, request=None, settled=True):
    return {
        "call_identity": identity,
        "activity_id": activity_id,
        "generation": 0,
        "claim_generation": claim,
        "attempt_id": f"{activity_id}:{claim}",
        "logical_group": "invoke:0",
        "ordinal": ordinal,
        "native_payload_digest": DIGEST,
        "request": request or {"model": "m", "messages": []},
        "provider": "openai",
        "configured_model": "m",
        "settlement": {"usage": {"total_tokens": 5, "latency": {"total_ms": 9}}}
        if settled
        else None,
    }


def test_round_batch_round_index_and_phase3_approval_decisions():
    run_id = uuid4()
    stream = _Stream()
    model = _activity(run_id, "model:2")
    tools = [_activity(run_id, f"tool:2:{n}:c{n}") for n in range(3)]
    approvals = [uuid4() for _ in range(3)]
    batch = uuid4()
    _request(stream, model, "model.call")
    stream.add("RoundBatchDeclared", round_index=2, call_order=[str(t) for t in tools])
    stream.add(
        "ApprovalBatchRequested",
        batch_id=str(batch),
        subjects=[
            {"approval_id": str(a), "subject_activity_id": str(t)}
            for a, t in zip(approvals, tools, strict=True)
        ],
    )
    stream.add("ApprovalDecided", approval_id=str(approvals[0]), decision="approved")
    stream.add("ApprovalDecided", approval_id=str(approvals[1]), decision="declined_with_feedback")
    stream.add("ApprovalBatchExpired", batch_id=str(batch), approval_ids=[str(approvals[2])])
    _request(
        stream,
        tools[0],
        "tool.call",
        parent_activity_id=str(model),
        public_data={"name": "read_file", "tool_call_id": "c0", "arguments": {"p": "/a"}},
    )
    steps, approval_events = stream.split()
    trajectory = build_trajectory(run_id, steps, approvals=approval_events, dispatches=())
    kinds = [(s.kind, s.decision) for s in trajectory.steps]
    assert kinds == [
        ("model_call", None),
        ("approval", "approved"),
        ("approval", "declined_with_feedback"),
        ("approval", "expired"),
        ("tool_call", None),
    ]
    assert trajectory.steps[0].logical_identity == "model:2"
    tool = trajectory.steps[-1]
    assert tool.round_index == 2
    assert tool.approval_required
    assert tool.approved
    assert tool.logical_identity == "tool:2:0:c0"
    assert tool.effect == "unknown"
    assert tool.args_digest
    assert tool.arg_digests == {"p": digest("/a")}
    assert "/a" not in tool.model_dump_json()
    assert [s.ordinal for s in trajectory.steps] == list(range(5))


def test_cassette_orders_by_dispatch_identity_marks_gaps_and_reasoning():
    run_id = uuid4()
    stream = _Stream()
    first, second = _activity(run_id, "model:0"), _activity(run_id, "model:1")
    _request(stream, first, "model.call")
    _request(stream, second, "model.call")
    retrieval = uuid4()
    _request(stream, retrieval, "retrieval.search")
    steps, approvals = stream.split()
    reasoning = {"model": "m", "messages": [{"role": "assistant", "reasoning_content": "x"}]}
    # Arrival order differs from identity order on purpose; capture time is irrelevant.
    dispatches = [
        _dispatch(second, 1, "s1", request=reasoning),
        _dispatch(first, 2, "f2"),
        _dispatch(first, 1, "f1"),
        _dispatch(first, 1, "f-retry", claim=2, settled=False),
        _dispatch(retrieval, 1, "embedding"),
    ]
    responses = [
        {"call_identity": "s1", "body": {"content": "done", "reasoning_ref": "c" * 64}},
        {"call_identity": "f1", "body": {"rejection": {"status": 429, "code": "rate_limit"}}},
    ]
    cassette = build_cassette(run_id, dispatches, responses, steps=steps, approvals=approvals)
    order = [(e.logical_identity, e.attempt, e.fallback_ordinal) for e in cassette.entries]
    m0, m1 = "model:0", "model:1"
    assert order == [(m0, 0, 1), (m0, 0, 2), (m0, 1, 1), (m1, 0, 1)]
    rejected, captureless, unsettled, final = cassette.entries
    assert rejected.rejection.status == 429
    assert rejected.gap is None
    assert captureless.response is None
    assert captureless.gap == "capture_missing"
    assert unsettled.gap == "unsettled"
    assert final.response.content == "done"
    assert final.replayable is False
    assert final.response.usage == {"total_tokens": 5}
    assert cassette.gap_count == 3
    assert not cassette.complete
    trajectory = build_trajectory(run_id, steps, approvals=approvals, dispatches=dispatches)
    assert [s.tokens for s in trajectory.steps] == [None, 5]  # unsettled send: unknown


def _history(run_id, path, result):
    stream = _Stream()
    model, tool = _activity(run_id, "model:0"), _activity(run_id, "tool:0:0:c0")
    approval = uuid4()
    _request(stream, model, "model.call")
    stream.add("ApprovalRequested", approval_id=str(approval), subject_activity_id=str(tool))
    stream.add("ApprovalDecided", approval_id=str(approval), decision="approved")
    _request(
        stream,
        tool,
        "tool.call",
        parent_activity_id=str(model),
        public_data={"name": "read_file", "tool_call_id": "c0", "arguments": {"p": path}},
    )
    stream.add(
        "ActivityCompleted",
        activity_id=str(tool),
        result_ref=f"execution/results/{tool}/{result}.json",
    )
    steps, approvals = stream.split()
    dispatches = [_dispatch(model, 1, f"{run_id}:m0")]
    return build_trajectory(run_id, steps, approvals=approvals, dispatches=dispatches)


def test_trajectory_digest_is_run_independent_but_content_sensitive():
    from app.domain.evaluation.trajectory import trajectory_digest

    first, second = _history(uuid4(), "/a", "e" * 64), _history(uuid4(), "/a", "e" * 64)
    assert first.run_id != second.run_id
    assert first.steps == second.steps
    assert trajectory_digest(first) == trajectory_digest(second)
    assert [s.logical_identity for s in first.steps] == [
        "model:0",
        "approval:tool:0:0:c0:0",
        "tool:0:0:c0",
    ]
    assert trajectory_digest(_history(uuid4(), "/b", "e" * 64)) != trajectory_digest(first)
    assert trajectory_digest(_history(uuid4(), "/a", "f" * 64)) != trajectory_digest(first)


def test_unmatched_activities_get_occurrence_keys_not_run_ids():
    run_id = uuid4()
    stream = _Stream()
    _request(stream, uuid4(), "child_run.start")
    _request(stream, uuid4(), "context.compact")
    _request(stream, uuid4(), "child_run.start")
    steps, approvals = stream.split()
    trajectory = build_trajectory(run_id, steps, approvals=approvals, dispatches=())
    identities = [s.logical_identity for s in trajectory.steps]
    assert identities == ["child_run:#0", "compaction:#0", "child_run:#1"]
    assert str(run_id) not in trajectory.model_dump_json(exclude={"run_id"})


def _replayable(request):
    run_id = uuid4()
    stream = _Stream()
    model = _activity(run_id, "model:0")
    _request(stream, model, "model.call")
    steps, approvals = stream.split()
    cassette = build_cassette(
        run_id,
        [_dispatch(model, 1, "x", request=request)],
        [{"call_identity": "x", "body": {"content": "ok"}}],
        steps=steps,
        approvals=approvals,
    )
    return cassette.entries[0].replayable


def test_reasoning_named_in_tool_or_output_schema_stays_replayable():
    schema = {
        "type": "object",
        "properties": {
            "reasoning": {"type": "string"},
            "reasoning_content": {"type": "string"},
            "thinking_blocks": {"type": "array"},
            "part": {"type": "reasoning", "thought": True},
        },
    }
    request = {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {"name": "f", "parameters": schema}}],
        "response_format": {"type": "json_schema", "json_schema": {"schema": schema}},
    }
    assert _replayable(request) is True


def test_thinking_continuation_in_messages_is_not_replayable():
    anthropic = {
        "model": "m",
        "messages": [
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "..."}]},
        ],
    }
    gemini = {"contents": [{"role": "model", "parts": [{"text": "t", "thought": True}]}]}
    openai = {"messages": [{"role": "assistant", "content": "", "reasoning_content": "r"}]}
    assert _replayable(anthropic) is False
    assert _replayable(gemini) is False
    assert _replayable(openai) is False


@pytest.mark.parametrize(
    "arguments",
    [
        {"x" * 129: 1},
        {"bad key": 1},
        {f"k{i}": i for i in range(65)},
        {"ok": 1, "SECRET RAW TEXT": 2},
    ],
)
def test_odd_or_oversized_argument_names_are_not_recorded(arguments):
    run_id = uuid4()
    stream = _Stream()
    _request(
        stream,
        _activity(run_id, "tool:0:0:c0"),
        "tool.call",
        public_data={"name": "t", "tool_call_id": "c0", "arguments": arguments},
    )
    steps, approval_events = stream.split()
    step = build_trajectory(run_id, steps, approvals=approval_events, dispatches=()).steps[0]
    assert step.args_digest
    assert step.arg_digests == {}
    assert "SECRET" not in step.model_dump_json()
