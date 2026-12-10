import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from app.domain.execution.definition import DefinitionPin
from app.domain.execution.effect import EffectOperationSpec, EffectState
from app.domain.execution.events import StoredEvent
from app.domain.execution.family import RunFamily
from app.domain.execution.run import DelegationRecord, RunState
from app.domain.execution.trace_identity import span_id_for, trace_id_for
from app.infrastructure.observability.genai_spans import (
    DerivedSpan,
    DispatchFact,
    GenAISpanDeriver,
)

ROOT = UUID("10000000-0000-0000-0000-000000000001")
CHILD = UUID("10000000-0000-0000-0000-000000000002")
TOOL_ACTIVITY = UUID("20000000-0000-0000-0000-000000000001")
CHILD_ACTIVITY = UUID("20000000-0000-0000-0000-000000000002")
MODEL_ACTIVITY = UUID("20000000-0000-0000-0000-000000000003")
INVOCATION = UUID("30000000-0000-0000-0000-000000000001")
APPROVAL = UUID("40000000-0000-0000-0000-000000000001")
CALL_IDENTITY = "50000000-0000-0000-0000-000000000001"
SESSION_ID = "session-123"
T0 = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)
PIN = DefinitionPin(
    family=RunFamily.AGENT,
    definition_version=3,
    manifest_digest="d" * 64,
    planner_version="agent-planner.v1",
    compiler_version="compiler.v1",
)


def _event(
    event_type: str,
    public: dict | None = None,
    internal: dict | None = None,
    *,
    stream_id: UUID = ROOT,
    occurred_at: datetime = T0 + timedelta(seconds=10),
) -> StoredEvent:
    return StoredEvent(
        event_id=UUID("90000000-0000-0000-0000-000000000001"),
        stream_type="run",
        stream_id=str(stream_id),
        stream_version=5,
        position=5,
        event_type=event_type,
        event_schema_version=1,
        public_payload=public or {},
        internal_payload=internal or {},
        secret_ref=None,
        owner_user_id="user-1",
        team_id=None,
        correlation_id=ROOT,
        causation_id=None,
        occurred_at=occurred_at,
        prev_hash="0" * 64,
        event_hash="a" * 64,
    )


def _state(run_id: UUID = ROOT, **overrides) -> RunState:
    values = {
        "run_id": run_id,
        "family": RunFamily.AGENT,
        "source_entity_type": "session",
        "source_entity_id": SESSION_ID,
        "definition_pin": PIN,
        "requested_activities": (
            (TOOL_ACTIVITY, "tool.call", 0),
            (CHILD_ACTIVITY, "child_run.start", 0),
            (MODEL_ACTIVITY, "model.call", 0),
        ),
    }
    values.update(overrides)
    return RunState(**values)


def _tool_completed(**public_data) -> StoredEvent:
    return _event(
        "ActivityCompleted",
        {
            "activity_id": str(TOOL_ACTIVITY),
            "generation": 0,
            "result_ref": "execution/results/x",
            "result_summary": "RESULT BODY summary",
            "decision_data": {},
            "public_data": {
                "kind": "tool",
                "tool_call_id": "call-1",
                "name": "github_search",
                "arguments": {"query": "SECRET-ARG-VALUE"},
                "status": "completed",
                "content": '{"success": true, "data": "RESULT BODY"}',
                **public_data,
            },
        },
        {"decision_digest": None},
    )


def _dispatch(**overrides) -> DispatchFact:
    values = {
        "call_identity": CALL_IDENTITY,
        "activity_id": MODEL_ACTIVITY,
        "activity_type": "model.call",
        "provider": "openai",
        "request_model": "fake-model",
        "response_model": "fake-model-2026",
        "usage": {"prompt_tokens": 120, "completion_tokens": 30, "cached_tokens": 64},
        "finish_reasons": ["stop"],
        "manifest_digest": "m" * 64,
        "reserved": True,
        "ttft_ms": 250,
        "created_at": T0 + timedelta(seconds=1),
        "settled_at": T0 + timedelta(seconds=3),
        "compaction_ordinal": None,
    }
    values.update(overrides)
    return DispatchFact(**values)


def _only(spans: list[DerivedSpan]) -> DerivedSpan:
    assert len(spans) == 1
    return spans[0]


def test_root_run_terminal_emits_invoke_agent_with_genai_attributes():
    span = _only(
        GenAISpanDeriver().derive(
            _event("RunCompleted", {"result_ref": None}),
            _state(),
            root_run_id=ROOT,
            activity_started_at=T0,
        )
    )
    assert span.name == "invoke_agent agent"
    assert span.trace_id == trace_id_for(ROOT)
    assert span.span_id == span_id_for("run", str(ROOT))
    assert span.parent_span_id is None
    assert (span.start, span.end) == (T0, T0 + timedelta(seconds=10))
    assert span.status == "ok"
    assert span.attributes["gen_ai.operation.name"] == "invoke_agent"
    assert span.attributes["gen_ai.agent.id"] == PIN.manifest_digest
    assert span.attributes["gen_ai.agent.name"] == "agent.v3"
    assert span.attributes["gen_ai.conversation.id"] == SESSION_ID
    assert span.attributes["opencitadel.run.id"] == str(ROOT)
    assert span.attributes["opencitadel.run.parent_id"] == ""
    assert span.attributes["opencitadel.run.purpose"] == "production"


def test_failed_run_is_error_with_reason_code():
    span = _only(
        GenAISpanDeriver().derive(
            _event("RunFailed", {"failure_code": "AGENT_ITERATION_LIMIT"}),
            _state(),
            root_run_id=ROOT,
        )
    )
    assert span.status == "error"
    assert span.attributes["error.type"] == "AGENT_ITERATION_LIMIT"


def test_child_run_parents_to_parent_activity_span():
    span = _only(
        GenAISpanDeriver().derive(
            _event("RunCompleted", {}, stream_id=CHILD),
            _state(CHILD, parent_run_id=ROOT, source_entity_type="agent_delegation"),
            root_run_id=ROOT,
            parent_activity_id=CHILD_ACTIVITY,
        )
    )
    assert span.trace_id == trace_id_for(ROOT)
    assert span.span_id == span_id_for("run", str(CHILD))
    assert span.parent_span_id == span_id_for("activity", str(CHILD_ACTIVITY))
    assert span.attributes["opencitadel.run.parent_id"] == str(ROOT)
    assert "gen_ai.conversation.id" not in span.attributes


def test_tool_completion_emits_execute_tool_with_invocation_id():
    span = _only(
        GenAISpanDeriver().derive(
            _tool_completed(),
            _state(),
            root_run_id=ROOT,
            activity_started_at=T0 + timedelta(seconds=4),
            invocation_id=INVOCATION,
            tool_pack="mcp",
        )
    )
    assert span.name == "execute_tool github_search"
    assert span.span_id == span_id_for("invocation", str(INVOCATION))
    assert span.parent_span_id == span_id_for("run", str(ROOT))
    assert span.start == T0 + timedelta(seconds=4)
    assert span.status == "ok"
    assert span.attributes["gen_ai.operation.name"] == "execute_tool"
    assert span.attributes["gen_ai.tool.name"] == "github_search"
    assert span.attributes["gen_ai.tool.call.id"] == str(INVOCATION)
    assert span.attributes["gen_ai.tool.type"] == "mcp"


def test_tool_invocation_and_pack_fall_back_to_effect_operation():
    effect = EffectState(
        spec=EffectOperationSpec(
            operation_id=INVOCATION,
            invocation_id=INVOCATION,
            run_id=ROOT,
            activity_id=TOOL_ACTIVITY,
            generation=0,
            provider_identity="a2a",
            contract_digest="c" * 64,
            arguments_digest="e" * 64,
            target_digest="f" * 64,
            idempotency_key=f"inv:{INVOCATION}",
            capability="dedupe_resolve",
        ),
        state="applied",
    )
    span = _only(
        GenAISpanDeriver().derive(
            _tool_completed(), _state(effect_operations=(effect,)), root_run_id=ROOT
        )
    )
    assert span.attributes["gen_ai.tool.call.id"] == str(INVOCATION)
    assert span.attributes["gen_ai.tool.type"] == "a2a"
    assert span.attributes["opencitadel.effect"] == "dedupe_resolve"
    assert span.attributes["opencitadel.effect.state"] == "applied"


def test_tool_without_invocation_uses_activity_identity_and_native_type():
    span = _only(
        GenAISpanDeriver().derive(
            _event(
                "ActivityFailed",
                {"activity_id": str(TOOL_ACTIVITY), "generation": 0, "failure_code": "X_FAILED"},
            ),
            _state(),
            root_run_id=ROOT,
        )
    )
    assert span.span_id == span_id_for("activity", str(TOOL_ACTIVITY))
    assert span.name == "execute_tool tool.call"
    assert span.status == "error"
    assert span.attributes["error.type"] == "X_FAILED"
    assert span.attributes["gen_ai.tool.type"] == "native"
    assert span.attributes["gen_ai.tool.call.id"] == str(TOOL_ACTIVITY)


def test_child_run_start_completion_is_execute_tool_on_activity_identity():
    span = _only(
        GenAISpanDeriver().derive(
            _event(
                "ActivityCompleted",
                {"activity_id": str(CHILD_ACTIVITY), "generation": 0, "public_data": {}},
            ),
            _state(),
            root_run_id=ROOT,
        )
    )
    assert span.name == "execute_tool child_run.start"
    assert span.span_id == span_id_for("activity", str(CHILD_ACTIVITY))


def test_non_tool_activity_and_non_terminal_events_emit_nothing():
    deriver = GenAISpanDeriver()
    model_done = _event(
        "ActivityCompleted",
        {"activity_id": str(MODEL_ACTIVITY), "generation": 0, "public_data": {}},
    )
    assert deriver.derive(model_done, _state(), root_run_id=ROOT) == []
    assert deriver.derive(_event("RunStarted"), _state(), root_run_id=ROOT) == []


def test_settlement_emits_chat_with_usage_and_ttft():
    event = _event(
        "ModelUsageRecorded", {}, {"call_identity": CALL_IDENTITY, "phase": "settlement"}
    )
    span = _only(GenAISpanDeriver().derive(event, _state(), root_run_id=ROOT, dispatch=_dispatch()))
    assert span.name == "chat fake-model"
    assert span.span_id == span_id_for("dispatch", CALL_IDENTITY)
    assert span.parent_span_id == span_id_for("run", str(ROOT))
    assert (span.start, span.end) == (T0 + timedelta(seconds=1), T0 + timedelta(seconds=3))
    attrs = span.attributes
    assert attrs["gen_ai.operation.name"] == "chat"
    assert attrs["gen_ai.provider.name"] == "openai"
    assert attrs["gen_ai.request.model"] == "fake-model"
    assert attrs["gen_ai.response.model"] == "fake-model-2026"
    assert attrs["gen_ai.usage.input_tokens"] == 120
    assert attrs["gen_ai.usage.output_tokens"] == 30
    assert attrs["gen_ai.usage.cache_read_input_tokens"] == 64
    assert attrs["gen_ai.response.finish_reasons"] == ["stop"]
    assert attrs["opencitadel.context.manifest_digest"] == "m" * 64
    assert attrs["opencitadel.budget.reserved"] is True
    assert attrs["opencitadel.stream.ttft_ms"] == 250


def test_settlement_unknown_usage_is_omitted_not_zero():
    event = _event(
        "ModelUsageRecorded", {}, {"call_identity": CALL_IDENTITY, "phase": "settlement"}
    )
    span = _only(
        GenAISpanDeriver().derive(
            event,
            _state(),
            root_run_id=ROOT,
            dispatch=_dispatch(usage={"prompt_tokens": 5, "cached_tokens": None}, ttft_ms=None),
        )
    )
    assert "gen_ai.usage.output_tokens" not in span.attributes
    assert "gen_ai.usage.cache_read_input_tokens" not in span.attributes
    assert "opencitadel.stream.ttft_ms" not in span.attributes


def test_dispatch_phase_or_missing_dispatch_emits_nothing():
    deriver = GenAISpanDeriver()
    dispatch_phase = _event(
        "ModelUsageRecorded", {}, {"call_identity": CALL_IDENTITY, "phase": "dispatch"}
    )
    settlement = _event(
        "ModelUsageRecorded", {}, {"call_identity": CALL_IDENTITY, "phase": "settlement"}
    )
    assert deriver.derive(dispatch_phase, _state(), root_run_id=ROOT, dispatch=_dispatch()) == []
    assert deriver.derive(settlement, _state(), root_run_id=ROOT) == []
    mismatched = _dispatch(call_identity="50000000-0000-0000-0000-000000000009")
    assert deriver.derive(settlement, _state(), root_run_id=ROOT, dispatch=mismatched) == []


def test_compact_dispatch_is_named_compact_with_ordinal():
    event = _event(
        "ModelUsageRecorded", {}, {"call_identity": CALL_IDENTITY, "phase": "settlement"}
    )
    span = _only(
        GenAISpanDeriver().derive(
            event,
            _state(),
            root_run_id=ROOT,
            dispatch=_dispatch(activity_type="context.compact", compaction_ordinal=2),
        )
    )
    assert span.name == "compact"
    assert span.span_id == span_id_for("dispatch", CALL_IDENTITY)
    assert span.attributes["opencitadel.compaction.ordinal"] == 2
    assert span.attributes["gen_ai.request.model"] == "fake-model"


def test_approval_decided_emits_wait_span():
    requested_at = T0 + timedelta(seconds=2)
    decided_at = T0 + timedelta(seconds=7)
    event = _event(
        "ApprovalDecided",
        {
            "approval_id": str(APPROVAL),
            "decision": "approved",
            "actor_user_id": "reviewer-1",
            "feedback": "REVIEWER FREE TEXT",
        },
        occurred_at=decided_at,
    )
    span = _only(
        GenAISpanDeriver().derive(
            event, _state(), root_run_id=ROOT, approval_requested_at=requested_at
        )
    )
    assert span.name == "approval.wait"
    assert span.span_id == span_id_for("approval", str(APPROVAL))
    assert span.parent_span_id == span_id_for("run", str(ROOT))
    assert (span.start, span.end) == (requested_at, decided_at)
    assert span.attributes["opencitadel.approval.batch_id"] == str(APPROVAL)
    assert span.attributes["opencitadel.approval.decision"] == "approved"
    assert span.attributes["opencitadel.approval.wait_ms"] == 5000
    assert "opencitadel.approval.tier" not in span.attributes
    assert "opencitadel.policy.decision" not in span.attributes
    blob = json.dumps(span.attributes)
    assert "REVIEWER FREE TEXT" not in blob
    assert "reviewer-1" not in blob


def test_approval_expired_and_phase_four_fields():
    event = _event(
        "ApprovalExpired",
        {"approval_id": str(APPROVAL), "tier": "high", "policy_decision": "require_approval"},
    )
    span = _only(
        GenAISpanDeriver().derive(event, _state(), root_run_id=ROOT, approval_requested_at=T0)
    )
    assert span.attributes["opencitadel.approval.decision"] == "expired"
    assert span.attributes["opencitadel.approval.tier"] == "high"
    assert span.attributes["opencitadel.policy.decision"] == "require_approval"


def test_capture_content_none_has_no_raw_text():  # P5-A03
    deriver = GenAISpanDeriver()
    spans = deriver.derive(_tool_completed(), _state(), root_run_id=ROOT, tool_pack="mcp")
    blob = json.dumps([s.attributes for s in spans])
    assert "SECRET-ARG-VALUE" not in blob
    assert "RESULT BODY" not in blob
    assert "opencitadel.content.preview" not in spans[0].attributes


def test_redacted_preview_is_bounded_1kb():
    deriver = GenAISpanDeriver(capture_content="redacted_preview")
    event = _tool_completed(
        content="ä" * 5000,
        arguments={"api_key": "sk-REAL-KEY", "query": "q"},
    )
    span = _only(deriver.derive(event, _state(), root_run_id=ROOT))
    preview = span.attributes["opencitadel.content.preview"]
    assert isinstance(preview, str)
    assert preview
    assert len(preview.encode()) <= 1024
    assert "sk-REAL-KEY" not in preview


def test_capture_content_rejects_unknown_mode():
    with pytest.raises(ValueError, match="capture_content"):
        GenAISpanDeriver(capture_content="full")  # type: ignore[arg-type]


def test_derivation_is_deterministic():
    deriver = GenAISpanDeriver()
    first = deriver.derive(_tool_completed(), _state(), root_run_id=ROOT)
    second = deriver.derive(_tool_completed(), _state(), root_run_id=ROOT)
    assert first == second


@pytest.mark.parametrize(
    ("name", "pack", "expected"),
    [
        ("shell_execute", "shell", "native"),
        ("code.execute", None, "code"),
        ("call_remote_agent", "a2a", "a2a"),
        ("read_file", "file", "native"),
    ],
)
def test_tool_type_mapping(name, pack, expected):
    span = _only(
        GenAISpanDeriver().derive(
            _tool_completed(name=name), _state(), root_run_id=ROOT, tool_pack=pack
        )
    )
    assert span.attributes["gen_ai.tool.type"] == expected


def test_child_run_parents_to_delegating_tool_span_via_delegation_record():
    delegation = DelegationRecord(
        delegation_id=UUID("60000000-0000-0000-0000-000000000001"),
        invocation_id=INVOCATION,
        activity_id=CHILD_ACTIVITY,
        child_run_id=CHILD,
        budget_fraction=0.5,
        status="completed",
    )
    parent = _state(delegations=(delegation,))
    deriver = GenAISpanDeriver()
    tool_span = _only(
        deriver.derive(
            _event(
                "ActivityCompleted",
                {"activity_id": str(CHILD_ACTIVITY), "generation": 0, "public_data": {}},
            ),
            parent,
            root_run_id=ROOT,
        )
    )
    child = _only(
        deriver.derive(
            _event("RunCompleted", {}, stream_id=CHILD),
            _state(CHILD, parent_run_id=ROOT, source_entity_type="agent_delegation"),
            root_run_id=ROOT,
            parent_activity_id=CHILD_ACTIVITY,
            parent_state=parent,
        )
    )
    assert tool_span.span_id == span_id_for("invocation", str(INVOCATION))
    assert child.parent_span_id == tool_span.span_id


def test_malformed_activity_id_emits_nothing():
    event = _event(
        "ActivityFailed",
        {"activity_id": "not-a-uuid", "generation": 0, "failure_code": "X_FAILED"},
    )
    assert GenAISpanDeriver().derive(event, _state(), root_run_id=ROOT) == []


def test_unknown_approval_request_time_omits_wait_ms():
    event = _event("ApprovalExpired", {"approval_id": str(APPROVAL)})
    span = _only(GenAISpanDeriver().derive(event, _state(), root_run_id=ROOT))
    assert "opencitadel.approval.wait_ms" not in span.attributes
    assert span.start == span.end == event.occurred_at
