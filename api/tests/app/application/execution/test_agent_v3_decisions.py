"""Agent v3 planner: declared round batches, scheduling, approvals and pins."""

from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest

from app.application.execution.decisions import next_command
from app.application.execution.decisions.agent import next_agent_command
from app.application.execution.decisions.agent_v3 import next_agent_v3_command, plan_agent_v3
from app.application.execution.decisions.base import (
    RETRYABLE_FAILURES,
    activity_identity,
    approval_identity,
    command,
    current_attempt,
    lifecycle_command,
    retry_backoff_seconds,
)
from app.application.execution.invocation_contracts import finalize_subject
from app.application.execution.run_context import run_execution_context
from app.composition.execution_definitions import build_code_definitions
from app.domain.execution.commands import CommandEnvelope
from app.domain.execution.events import StoredEvent
from app.domain.execution.family import RunFamily
from app.domain.execution.run import (
    DeclareRoundBatchPayloadV2,
    RunAggregate,
    RunStatus,
    decision_data_digest,
)
from app.domain.execution.tool_contract import ToolApprovalSubject
from app.domain.runtime_policy import AgentExecutionPolicy, ExecutionPolicy
from tests.app.application.execution.test_family_decisions import NOW
from tests.app.application.execution.test_family_decisions import _state as family_state

REGISTRY = build_code_definitions()


def _manifest(version: int, family: RunFamily = RunFamily.AGENT):
    return next(
        value
        for value in REGISTRY.manifests
        if value.family == family and value.definition_version == version
    )


def _state(version: int = 3, *, policy: ExecutionPolicy | None = None):
    value = _manifest(version)
    if policy is None:
        policy = ExecutionPolicy(agent=AgentExecutionPolicy(retrieval_mode="always"))
    return family_state(
        RunFamily.AGENT, policy=policy, definition_pin=value.pin, definition_manifest=value
    )


def _next(state, outcomes):
    return next_command(
        state, run_execution_context(state), outcomes=outcomes, now=NOW, definitions=REGISTRY
    )


def _call(call_id, *, name="read", group="none", effect="read_only", approval=False, **extra):
    return {
        "call_id": call_id,
        "name": name,
        "arguments": {"q": call_id},
        "requires_approval": approval,
        "risk_summary": f"Run {name}",
        "activity_type": "tool.call",
        "concurrency_group": group,
        "effect": effect,
        **extra,
    }


def ro(call_id):
    return _call(call_id)


def shell(call_id):
    return _call(call_id, name="shell", group="shell")


def write(call_id, *, approval=True):
    return _call(call_id, name="write", effect="external_write", approval=approval)


def ask(call_id):
    return _call(
        call_id,
        name="ask_user",
        effect="interactive",
        approval=True,
        approval_kind="clarification",
        approval_choices=["yes", "no"],
    )


def _settle(
    state, activity_id, outcomes, data=None, *, status="succeeded", failure_code="TOOL_FAILED"
):
    if data is not None:
        outcomes[activity_id] = data
    return state.model_copy(
        update={
            "stream_version": state.stream_version + 1,
            "active_activity_ids": tuple(
                item for item in state.active_activity_ids if item != activity_id
            ),
            "settled_activities": (*state.settled_activities, (activity_id, status, 0)),
            "activity_results": (
                *state.activity_results,
                (
                    activity_id,
                    0,
                    f"result://{activity_id}",
                    None,
                    decision_data_digest(data) if data is not None else None,
                ),
            )
            if status == "succeeded"
            else state.activity_results,
            "activity_failure_codes": state.activity_failure_codes
            if status == "succeeded"
            else (*state.activity_failure_codes, (activity_id, 0, failure_code)),
        }
    )


def _apply(state, registered):
    aggregate = RunAggregate()
    envelope = CommandEnvelope(
        command_id=registered.command_id,
        command_type=registered.command_type,
        command_schema_version=registered.command_schema_version,
        stream_type="run",
        stream_id=str(state.run_id),
        expected_stream_version=registered.expected_stream_version,
        owner_user_id=state.owner_user_id,
        team_id=state.team_id,
        correlation_id=state.correlation_id,
        causation_id=None,
        issued_at=NOW,
        payload=registered.payload,
    )
    for event in aggregate.decide(state, envelope).events:
        state = aggregate.evolve(
            state,
            StoredEvent(
                **event.model_dump(),
                position=state.stream_version + 1,
                event_id=uuid4(),
                stream_type="run",
                stream_id=str(state.run_id),
                stream_version=state.stream_version + 1,
                owner_user_id=state.owner_user_id,
                team_id=state.team_id,
                correlation_id=state.correlation_id,
                causation_id=registered.command_id,
                occurred_at=NOW,
                prev_hash="0" * 64,
                event_hash="1" * 64,
            ),
        )
    return state


def _run_to_model(state, outcomes, *, round_index=0):
    """Settle retrieval/context steps until the model call of ``round_index``."""
    while True:
        request = _next(state, outcomes)
        assert request is not None
        assert request.command_type == "RequestActivity"
        kind = request.payload["activity_type"]
        identity = UUID(request.payload["activity_id"])
        if kind == "model.call":
            assert request.payload["input_payload"]["round"] == round_index
            return state, request
        data = (
            {"context_status": "ready", "context_digest": "e" * 64}
            if kind == "context.prepare"
            else None
        )
        assert kind in {"retrieval.search", "context.prepare"}
        state = _settle(state, identity, outcomes, data)


def _v3_state_after_model(calls, *, policy=None, version=3):
    outcomes = {}
    state, request = _run_to_model(_state(version, policy=policy), outcomes)
    state = _settle(state, UUID(request.payload["activity_id"]), outcomes, {"tool_calls": calls})
    return state, outcomes


def _declared(calls, *, policy=None):
    state, outcomes = _v3_state_after_model(calls, policy=policy)
    declaration = _next(state, outcomes)
    assert declaration.command_type == "DeclareRoundBatch"
    return _apply(state, declaration), outcomes, declaration


def _tool_id(state, round_index, call_index, call_id):
    return activity_identity(state, f"tool:{round_index}:{call_index}:{call_id}")


def test_p3_a28_same_state_two_planner_invocations_identical_commands():
    state, outcomes = _v3_state_after_model([ro("a"), ro("b"), shell("c")])
    first, second = _next(state, outcomes), _next(state, outcomes)
    assert first == second
    assert first.command_type == "DeclareRoundBatch"
    assert first == next_agent_v3_command(
        state, run_execution_context(state), outcomes=outcomes, now=NOW
    )
    assert [c["dispatch_now"] for c in first.payload["calls"]] == [True, True, True]
    payload = DeclareRoundBatchPayloadV2.model_validate(first.payload)
    assert payload.round_index == 0
    assert payload.approvals == ()
    assert [call.concurrency_group for call in payload.calls] == ["none", "none", "shell"]
    assert [call.activity_id for call in payload.calls] == [
        _tool_id(state, 0, index, call_id) for index, call_id in enumerate("abc")
    ]
    applied = _apply(state, first)
    assert len(applied.active_activity_ids) == 3
    assert applied.rounds[0].call_order == tuple(call.activity_id for call in payload.calls)


def test_p3_parallel_limit_holds_back_calls_then_requests_v5_one_at_a_time():
    policy = ExecutionPolicy(agent=AgentExecutionPolicy(parallel_tool_calls=2))
    state, outcomes, declaration = _declared([ro("a"), ro("b"), ro("c")], policy=policy)
    assert [c["dispatch_now"] for c in declaration.payload["calls"]] == [True, True, False]
    assert _next(state, outcomes) is None
    state = _settle(state, _tool_id(state, 0, 0, "a"), outcomes)
    request = _next(state, outcomes)
    assert request.command_type == "RequestActivity"
    assert request.command_schema_version == 5
    assert request.payload["activity_id"] == str(_tool_id(state, 0, 2, "c"))
    assert request.payload["activity_type"] == "tool.call"
    assert request.payload["round_index"] == 0
    assert request.payload["concurrency_group"] == "none"
    assert request.payload["attempt"] == 0
    assert request.payload["input_payload"]["tool_call"]["call_id"] == "c"


def test_p3_round_waits_until_all_terminal_before_next_model_call():
    state, outcomes, _ = _declared([ro("a"), ro("b"), ro("c")])
    state = _settle(state, _tool_id(state, 0, 0, "a"), outcomes)
    state = _settle(state, _tool_id(state, 0, 1, "b"), outcomes)
    assert _next(state, outcomes) is None  # idle，不进入下一轮
    state = _settle(state, _tool_id(state, 0, 2, "c"), outcomes)
    following = _next(state, outcomes)
    assert following.payload["activity_type"] == "context.prepare"
    assert following.payload["input_payload"]["round"] == 1


def test_p3_serial_effect_runs_alone_and_blocks_later_calls():
    state, outcomes, declaration = _declared([ro("a"), write("b", approval=False), ro("c")])
    assert [c["dispatch_now"] for c in declaration.payload["calls"]] == [True, False, False]
    state = _settle(state, _tool_id(state, 0, 0, "a"), outcomes)
    barrier = _next(state, outcomes)
    assert barrier.payload["activity_id"] == str(_tool_id(state, 0, 1, "b"))
    state = _apply(state, barrier)
    assert _next(state, outcomes) is None
    state = _settle(state, _tool_id(state, 0, 1, "b"), outcomes)
    assert _next(state, outcomes).payload["activity_id"] == str(_tool_id(state, 0, 2, "c"))


def test_p3_review_duplicate_call_id_or_17_calls_invalidates_whole_round():
    state, outcomes = _v3_state_after_model([ro("x"), ro("x")])
    assert _next(state, outcomes).payload["failure_code"] == "MODEL_TOOL_DECISION_INVALID"
    state, outcomes = _v3_state_after_model([ro(str(i)) for i in range(17)])
    assert _next(state, outcomes).payload["failure_code"] == "MODEL_TOOL_DECISION_INVALID"
    policy = ExecutionPolicy(agent=AgentExecutionPolicy(max_tool_calls_per_round=2))
    state, outcomes = _v3_state_after_model([ro("a"), ro("b"), ro("c")], policy=policy)
    assert _next(state, outcomes).payload["failure_code"] == "MODEL_TOOL_DECISION_INVALID"


def test_p3_unknown_activity_type_invalidates_round():
    state, outcomes = _v3_state_after_model([{**ro("a"), "activity_type": "shell.exec"}])
    assert _next(state, outcomes).payload["failure_code"] == "MODEL_TOOL_DECISION_INVALID"


def test_p3_approval_batch_keeps_free_calls_running_then_waits():
    state, outcomes, declaration = _declared([ro("a"), write("b")])
    calls = declaration.payload["calls"]
    assert [(c["requires_approval"], c["dispatch_now"]) for c in calls] == [
        (False, True),
        (True, False),
    ]
    approvals = declaration.payload["approvals"]
    gated = _tool_id(state, 0, 1, "b")
    assert [item["subject_activity_id"] for item in approvals] == [str(gated)]
    assert approvals[0]["approval_id"] == str(approval_identity(state, "tool:0:1:b"))
    assert declaration.payload["batch_id"] == str(
        uuid5(NAMESPACE_URL, f"opencitadel:{state.run_id}:approval-batch:0:0")
    )
    # Waiting model A: the batch does not move the Run out of RUNNING.
    assert state.status == RunStatus.RUNNING
    assert len(state.pending_approvals) == 1
    assert _next(state, outcomes) is None  # free call still active
    state = _settle(state, _tool_id(state, 0, 0, "a"), outcomes)
    waiting = _next(state, outcomes)
    assert waiting.command_type == "WaitRun"
    assert waiting.payload == {"reason": "approval"}


def _decided(state, approval_key, decision, feedback=""):
    """Record a decision the way DecideApproval (+ RunResumed when waiting) would."""
    approval_id = approval_identity(state, approval_key)
    return state.model_copy(
        update={
            "stream_version": state.stream_version + 1,
            "status": RunStatus.RUNNING,
            "wait_reason": None,
            "pending_approvals": tuple(
                item for item in state.pending_approvals if item.approval_id != approval_id
            ),
            "approval_decisions": (
                *state.approval_decisions,
                (approval_id, decision, feedback),
            ),
        }
    )


def test_p3_approved_batch_member_is_requested_with_round_fields():
    state, outcomes, _ = _declared([ro("a"), write("b")])
    state = _settle(state, _tool_id(state, 0, 0, "a"), outcomes)
    state = _decided(state, "tool:0:1:b", "approved")
    request = _next(state, outcomes)
    assert request.command_type == "RequestActivity"
    assert request.payload["activity_id"] == str(_tool_id(state, 0, 1, "b"))
    assert request.payload["round_index"] == 0


def test_p3_declined_with_feedback_is_terminal_for_the_round():
    state, outcomes, _ = _declared([ro("a"), write("b")])
    state = _settle(state, _tool_id(state, 0, 0, "a"), outcomes)
    state = _decided(state, "tool:0:1:b", "declined_with_feedback", "use another path")
    following = _next(state, outcomes)
    assert following.payload["activity_type"] == "context.prepare"
    assert following.payload["input_payload"]["round"] == 1


def test_p3_clarification_approval_is_never_batched():
    state, outcomes, declaration = _declared([ask("q")])
    assert declaration.payload["approvals"] == []
    assert declaration.payload["calls"][0]["requires_approval"] is True
    assert declaration.payload["calls"][0]["dispatch_now"] is False
    single = _next(state, outcomes)
    assert single.command_type == "RequestApproval"
    assert single.payload["choices"] == ["yes", "no"]
    assert single.payload["approval_id"] == str(approval_identity(state, "tool:0:0:q"))


def test_p3_failed_call_drains_active_calls_before_failing_run():
    state, outcomes, _ = _declared([ro("a"), ro("b")])
    state = _settle(state, _tool_id(state, 0, 0, "a"), outcomes, status="failed")
    assert _next(state, outcomes) is None
    state = _settle(state, _tool_id(state, 0, 1, "b"), outcomes)
    failure = _next(state, outcomes)
    assert failure.command_type == "FailRun"
    assert failure.payload["failure_code"] == "TOOL_FAILED"


def test_p3_contract_drift_isolates_one_call_and_later_calls_still_run():
    state, outcomes, _ = _declared([ro("a"), ro("b"), ro("c")])
    a, b, c = (_tool_id(state, 0, i, name) for i, name in enumerate("abc"))
    # The first call's contract drifts; the round's other calls keep going.
    state = _settle(state, a, outcomes, status="failed", failure_code="TOOL_CONTRACT_CHANGED")
    assert _next(state, outcomes) is None  # b and c still in flight, nothing to add
    state = _settle(state, b, outcomes)
    assert _next(state, outcomes) is None
    state = _settle(state, c, outcomes)
    wait = _next(state, outcomes)
    assert wait.command_type == "WaitRun"
    assert wait.payload == {"reason": "contract_changed"}


def test_p3_contract_drift_dispatches_held_back_ready_calls_before_waiting():
    policy = ExecutionPolicy(agent=AgentExecutionPolicy(parallel_tool_calls=1))
    state, outcomes, declaration = _declared([ro("a"), ro("b")], policy=policy)
    assert [call["dispatch_now"] for call in declaration.payload["calls"]] == [True, False]
    a, b = _tool_id(state, 0, 0, "a"), _tool_id(state, 0, 1, "b")
    state = _settle(state, a, outcomes, status="failed", failure_code="TOOL_AUTHORIZATION_CHANGED")
    request = _next(state, outcomes)
    assert request.command_type == "RequestActivity"
    assert request.payload["activity_id"] == str(b)
    state = _settle(_apply(state, request), b, outcomes)
    wait = _next(state, outcomes)
    assert wait.payload == {"reason": "authorization_changed"}


def test_p3_no_tool_calls_completes_and_model_payload_carries_parallelism():
    outcomes = {}
    policy = ExecutionPolicy(agent=AgentExecutionPolicy(parallel_tool_calls=3))
    state, request = _run_to_model(_state(policy=policy), outcomes)
    assert request.payload["input_payload"]["parallel_tool_calls"] == 3
    assert request.payload["input_payload"]["round"] == 0
    assert request.payload["input_payload"]["allow_tools"] is True
    state = _settle(state, UUID(request.payload["activity_id"]), outcomes, {"tool_calls": []})
    done = _next(state, outcomes)
    assert done.command_type == "CompleteRun"
    assert done.payload == {"result_ref": f"result://{request.payload['activity_id']}"}


def test_p3_sequential_step_already_active_is_idle_not_resubmitted():
    outcomes = {}
    state, request = _run_to_model(_state(), outcomes)
    state = _apply(state, request)
    assert state.active_activity_ids
    assert _next(state, outcomes) is None


def test_p3_v2_pin_still_uses_legacy_planner():
    state, outcomes = _v3_state_after_model([ro("a"), ro("b")], version=2)
    assert REGISTRY.resolve(state.definition_pin).planner.__name__ == "_plan_agent"
    first = _next(state, outcomes)
    assert first.command_type == "RequestActivity"
    assert first.payload["activity_id"] == str(_tool_id(state, 0, 0, "a"))
    assert first == next_agent_command(
        state, run_execution_context(state), outcomes=outcomes, now=NOW
    )


def test_p3_v3_definitions_are_heads_and_bind_the_v3_planner():
    from app.application.execution import activity_types
    from app.composition.execution_definitions import initial_definition_heads

    heads = {value.family: value for value in initial_definition_heads(REGISTRY)}
    # Phase 4 made Agent v4 (v3 + tool.preview), then v5 (v4 +
    # safety.classify) the head; v3 stays registered.
    assert heads[RunFamily.AGENT].definition_version == 5
    agent, ask_v3 = _manifest(3), heads[RunFamily.ASK]
    assert (
        agent.definition_version,
        agent.planner_version,
        agent.compiler_version,
        agent.context_protocol_version,
    ) == (3, "agent.v3", "context.v3", 3)
    assert agent.context_policy.compactions_per_round == 4
    v2 = _manifest(2)
    assert {item.activity_type for item in agent.handlers} == {
        *(item.activity_type for item in v2.handlers),
        activity_types.CHILD_RUN_START,
    }
    assert activity_types.CHILD_RUN_START not in {item.activity_type for item in v2.handlers}
    assert REGISTRY.resolve(agent.pin).planner is plan_agent_v3
    assert (ask_v3.definition_version, ask_v3.planner_version) == (3, "ask.v3")
    assert (ask_v3.compiler_version, ask_v3.context_protocol_version) == ("context.v3", 3)
    assert REGISTRY.resolve(ask_v3.pin).planner.__name__ == "_plan_ask"


def test_p3_base_identity_attempt_and_command_versions():
    state = _state()
    assert activity_identity(state, "tool:0:0:a") == activity_identity(
        state, "tool:0:0:a", attempt=0
    )
    assert activity_identity(state, "tool:0:0:a", attempt=1) == uuid5(
        NAMESPACE_URL, f"opencitadel:{state.run_id}:activity:0:tool:0:0:a:attempt:1"
    )
    assert current_attempt(state, "tool:0:0:a") == 0
    retried = state.model_copy(update={"activity_attempts": (("tool:0:0:a", 2),)})
    assert current_attempt(retried, "tool:0:0:a") == 2
    versions = {
        "RequestActivity": 5,
        # Phase 4 (policy evaluation) appended DeclareRoundBatch v2 / RequestApproval v3,
        # and (T2 quorum) DecideApproval v4 / DecideApprovalBatch v2.
        "DeclareRoundBatch": 2,
        "DecideApproval": 4,
        "DecideApprovalBatch": 2,
        "RetryActivity": 1,
        "RecordToolExposure": 1,
        "RecordPlanVersion": 1,
        "ExpireApproval": 2,
        "RequestApproval": 3,
    }
    for name, version in versions.items():
        assert command(state, name, {}).command_schema_version == version


def test_p3_lifecycle_round_batches_does_not_idle_running_with_active():
    state = _state().model_copy(update={"active_activity_ids": (UUID(int=1),)})
    assert lifecycle_command(state) == (True, None)
    assert lifecycle_command(state, round_batches=True) == (False, None)


def test_p3_projector_arms_decision_due_at_while_running_with_active():
    from app.infrastructure.execution.postgres_formal_projector import decision_due_at

    running = _state().model_copy(update={"active_activity_ids": (UUID(int=1),)})
    assert decision_due_at(running, NOW) == NOW
    assert decision_due_at(running.model_copy(update={"active_activity_ids": ()}), NOW) == NOW
    assert decision_due_at(running.model_copy(update={"status": RunStatus.QUEUED}), NOW) == NOW
    waiting = running.model_copy(update={"status": RunStatus.WAITING, "wait_reason": "approval"})
    assert decision_due_at(waiting, NOW) is None
    assert decision_due_at(running.model_copy(update={"status": RunStatus.COMPLETED}), NOW) is None


@pytest.mark.asyncio
async def test_p3_decision_worker_injects_ttl_into_round_batch(monkeypatch):
    from app.application.execution import decision_worker as module
    from tests.app.application.execution.test_decision_worker import Service, Source

    state, outcomes = _v3_state_after_model([ro("a"), write("b")])
    declaration = _next(state, outcomes)
    monkeypatch.setattr(module, "next_command", lambda *args, **kwargs: declaration)
    service = Service()

    async def approval_ttl(now):
        return 45

    worker = module.DecisionWorker(
        source=Source(), run_service=service, approval_ttl_minutes=approval_ttl
    )
    await worker.run_once(now=NOW, limit=1)
    submitted = service.commands[0][0]
    assert submitted.payload["ttl_minutes"] == 45
    assert submitted.command_id == uuid5(
        NAMESPACE_URL, f"opencitadel:{declaration.command_id}:ttl:45"
    )
    DeclareRoundBatchPayloadV2.model_validate(submitted.payload)


def test_p3_model_call_normalization_limit_is_a_parameter():
    from app.application.execution.activities.model_call import _normalize_tool_calls
    from app.application.execution.tool_catalog import ToolDefinition

    definition = ToolDefinition(
        name="read", tool_schema={}, requires_approval=False, risk_summary="Read"
    )
    raw = [
        {"id": f"c{index}", "function": {"name": "read", "arguments": "{}"}} for index in range(3)
    ]
    assert len(_normalize_tool_calls(raw, (definition,))) == 3
    assert _normalize_tool_calls(raw, (definition,), max_calls=2) is None
    seventeen = [
        {"id": f"c{index}", "function": {"name": "read", "arguments": "{}"}} for index in range(17)
    ]
    assert _normalize_tool_calls(seventeen, (definition,)) is None


def _subject(call_id, name, arguments, originating):
    return finalize_subject(
        ToolApprovalSubject(
            invocation_id=UUID(int=0),
            originating_activity_id=originating,
            tool_call_id=call_id,
            tool_name=name,
            contract_ref=f"object://contract/{name}",
            contract_object_digest="1" * 64,
            contract_digest="2" * 64,
            arguments_digest="3" * 64,
            target_digest="4" * 64,
            scope_digest="5" * 64,
            authorization_epoch="6" * 64,
        ),
        arguments,
    )


def _model_zero():
    return activity_identity(_state(), "model:0")


def _command(state, name, payload, version=1):
    from app.domain.execution.commands import RegisteredCommand

    return RegisteredCommand(
        command_id=uuid4(),
        command_type=name,
        command_schema_version=version,
        run_id=state.run_id,
        expected_stream_version=None,
        payload=payload,
    )


def test_p3_renewal_dispatches_replacement_in_round_and_never_reuses_old_approval():
    arguments = {"key": "original"}
    subject = _subject("w", "write", arguments, _model_zero())
    gated = {**write("w"), "arguments": arguments, "subject": subject.model_dump(mode="json")}
    state, outcomes, declaration = _declared([ro("a"), gated])
    old_approval = approval_identity(state, "tool:0:1:w")
    assert declaration.payload["approvals"][0]["subject_digest"] == subject.digest
    state = _settle(state, _tool_id(state, 0, 0, "a"), outcomes)
    state = _decided(state, "tool:0:1:w", "approved")
    first = _next(state, outcomes)
    assert first.payload["subject_digest"] == subject.digest
    state = _apply(state, first)
    original_id = _tool_id(state, 0, 1, "w")
    state = _settle(
        state, original_id, outcomes, status="failed", failure_code="TOOL_CONTRACT_CHANGED"
    )
    wait = _next(state, outcomes)
    assert wait.payload == {"reason": "contract_changed"}
    state = _apply(state, wait)
    refresh_id = uuid4()
    state = _apply(
        state,
        _command(
            state,
            "RefreshToolIntent",
            {
                "refresh_id": str(refresh_id),
                "activity_id": str(original_id),
                "expected_subject_digest": subject.digest,
                "actor_user_id": "user-1",
                "reason": "Reviewed changed contract",
            },
        ),
    )
    renewal = state.tool_intent_refreshes[-1]
    prepare = _next(state, outcomes)
    assert prepare.payload["activity_type"] == "tool.intent_refresh"
    assert prepare.payload["activity_id"] == str(renewal.prepare_activity_id)
    state = _apply(state, prepare)
    assert _next(state, outcomes) is None  # prepare in flight
    renewed = _subject("w", "write", arguments, renewal.prepare_activity_id).model_copy(
        update={"contract_digest": "7" * 64}
    )
    state = _settle(
        state,
        renewal.prepare_activity_id,
        outcomes,
        {"tool_call": {**gated, "subject": renewed.model_dump(mode="json")}},
    )
    approval = _next(state, outcomes)
    assert approval.command_type == "RequestApproval"
    renewed_key = f"tool:0:1:w:refresh:{refresh_id}"
    assert approval.payload["approval_id"] == str(approval_identity(state, renewed_key))
    assert approval.payload["approval_id"] != str(old_approval)
    assert approval.payload["subject_digest"] == renewed.digest
    state = _decided(_apply(state, approval), renewed_key, "approved")
    execute = _next(state, outcomes)
    assert execute.command_type == "RequestActivity"
    assert execute.payload["activity_id"] == str(renewal.replacement_activity_id)
    assert execute.payload["invocation_id"] == str(renewed.invocation_id)
    assert execute.payload["round_index"] == 0
    state = _settle(_apply(state, execute), renewal.replacement_activity_id, outcomes)
    following = _next(state, outcomes)
    assert following.payload["activity_type"] == "context.prepare"
    assert following.payload["input_payload"]["round"] == 1


def _feedback_round():
    arguments = {"question": "Where to deploy?"}
    subject = _subject("deploy", "deploy", arguments, _model_zero())
    call = _call(
        "deploy",
        name="deploy",
        effect="external_write",
        approval=True,
        approval_kind="clarification",
        approval_choices=["stage", "prod"],
        approval_feedback_param="target",
        subject=subject.model_dump(mode="json"),
    )
    call["arguments"] = arguments
    state, outcomes, declaration = _declared([call])
    assert declaration.payload["approvals"] == []
    choice = _next(state, outcomes)
    assert choice.command_type == "RequestApproval"
    assert choice.payload["approval_id"] == str(approval_identity(state, "tool:0:0:deploy"))
    assert choice.payload["choices"] == ["stage", "prod"]
    assert choice.payload["subject"] is None
    state = _decided(_apply(state, choice), "tool:0:0:deploy", "approved", "prod")
    merged = {**arguments, "target": "prod"}
    finalized = finalize_subject(subject, merged)
    final = _next(state, outcomes)
    assert final.command_type == "RequestApproval"
    final_key = f"tool:0:0:deploy:final:{finalized.digest}"
    assert final.payload["approval_id"] == str(approval_identity(state, final_key))
    assert final.payload["approval_kind"] == "tool_effect"
    assert final.payload["subject_digest"] == finalized.digest
    return _apply(state, final), outcomes, final_key, merged, finalized


def test_p3_feedback_clarification_requests_final_approval_then_dispatches_merged_intent():
    state, outcomes, final_key, merged, finalized = _feedback_round()
    state = _decided(state, final_key, "approved")
    execute = _next(state, outcomes)
    assert execute.command_type == "RequestActivity"
    assert execute.payload["activity_id"] == str(_tool_id(state, 0, 0, "deploy"))
    assert execute.payload["input_payload"]["tool_call"]["arguments"] == merged
    assert execute.payload["subject_digest"] == finalized.digest
    assert "approval_feedback" not in execute.payload["input_payload"]
    state = _apply(state, execute)
    assert state.active_activity_ids == (_tool_id(state, 0, 0, "deploy"),)


def test_p3_final_approval_declined_with_feedback_is_terminal_without_cancelling():
    state, outcomes, final_key, _, _ = _feedback_round()
    state = _decided(state, final_key, "declined_with_feedback", "not today")
    following = _next(state, outcomes)
    # Declined calls are terminal: no tool request, Run keeps going (context.prepare
    # backfills the TOOL_DECLINED placeholder for the next model turn).
    assert following.command_type == "RequestActivity"
    assert following.payload["activity_type"] == "context.prepare"
    assert following.payload["input_payload"]["round"] == 1
    assert state.status == RunStatus.RUNNING


# --- P3-03: activity-level retry -------------------------------------------


def _resume(state):
    resumed = _apply(state, command(state, "ResumeRun", {}))
    assert resumed.status == RunStatus.RUNNING
    return resumed


def _fail_requested(state, request, outcomes, failure_code):
    """Dispatch ``request`` through the aggregate, then settle it failed."""
    state = _apply(state, request)
    return _settle(
        state,
        UUID(request.payload["activity_id"]),
        outcomes,
        status="failed",
        failure_code=failure_code,
    )


def _v3_state_at_model(rounds_done, outcomes, *, policy=None):
    """Complete ``rounds_done`` tool rounds; return the next round's model request."""
    state = _state(policy=policy)
    for round_index in range(rounds_done + 1):
        state, request = _run_to_model(state, outcomes, round_index=round_index)
        if round_index == rounds_done:
            return state, request
        call_id = f"c{round_index}"
        state = _settle(
            state, UUID(request.payload["activity_id"]), outcomes, {"tool_calls": [ro(call_id)]}
        )
        state = _apply(state, _next(state, outcomes))
        state = _settle(state, _tool_id(state, round_index, 0, call_id), outcomes)
    raise AssertionError("unreachable")


def test_p3_a07_model_call_5xx_round_two_schedules_attempt_one_without_generation_bump():
    outcomes = {}
    state, request = _v3_state_at_model(2, outcomes)
    assert request.payload["activity_id"] == str(activity_identity(state, "model:2"))
    assert request.payload["attempt"] == 0
    state = _fail_requested(state, request, outcomes, "MODEL_PROVIDER_UNAVAILABLE")
    settled_before = set(state.settled_activities)

    cmd = _next(state, outcomes)
    assert cmd.command_type == "RetryActivity"
    assert cmd.command_schema_version == 1
    assert cmd.payload == {
        "activity_key": "model:2",
        "failed_activity_id": request.payload["activity_id"],
        "attempt": 1,
        "backoff_seconds": 10,
    }
    after_retry = _apply(state, cmd)
    assert after_retry.retry_generation == 0
    assert after_retry.status == RunStatus.WAITING
    assert after_retry.wait_reason == "activity_retry"
    assert _next(after_retry, outcomes) is None  # the durable timer resumes the Run

    nxt = _next(_resume(after_retry), outcomes)
    assert nxt.command_type == "RequestActivity"
    assert nxt.payload["activity_type"] == "model.call"
    assert nxt.payload["attempt"] == 1
    assert nxt.payload["input_payload"]["round"] == 2
    assert UUID(nxt.payload["activity_id"]) == activity_identity(state, "model:2", attempt=1)
    # Rounds 0/1 (and the failed attempt) keep their outcomes: zero re-runs.
    assert set(after_retry.settled_activities) >= settled_before
    redispatched = _apply(_resume(after_retry), nxt)
    assert redispatched.active_activity_ids == (UUID(nxt.payload["activity_id"]),)


def test_p3_retry_backoff_5s_doubling_capped_300():
    assert [retry_backoff_seconds(a) for a in (0, 1, 2, 6, 7)] == [5, 10, 20, 300, 300]


def test_p3_retryable_failure_codes_are_pinned():
    expected = {
        "MODEL_PROVIDER_UNAVAILABLE",
        "MODEL_CALL_TIMEOUT",
        "ACTIVITY_TIMEOUT",
        "ACTIVITY_DEFERRED_LIMIT",
        "CONTEXT_PREPARATION_TRANSIENT",
    }
    assert expected == RETRYABLE_FAILURES


def test_p3_max_attempts_three_then_fail_run():
    outcomes = {}
    state, request = _v3_state_at_model(0, outcomes)
    backoffs = []
    # max_attempts counts runs: the default 3 allows attempts 0, 1 and 2.
    for attempt in range(2):
        assert request.payload["attempt"] == attempt
        state = _fail_requested(state, request, outcomes, "MODEL_CALL_TIMEOUT")
        retry = _next(state, outcomes)
        assert retry.command_type == "RetryActivity"
        assert retry.payload["attempt"] == attempt + 1
        backoffs.append(retry.payload["backoff_seconds"])
        state = _resume(_apply(state, retry))
        request = _next(state, outcomes)
    assert backoffs == [10, 20]
    assert request.payload["attempt"] == 2
    state = _fail_requested(state, request, outcomes, "MODEL_CALL_TIMEOUT")
    failure = _next(state, outcomes)
    # The third failure ends the Run; there is no fourth run, and exhausted
    # activity attempts never fall back to a generation bump.
    assert failure.command_type == "FailRun"
    assert failure.payload == {"failure_code": "MODEL_CALL_TIMEOUT", "retryable": False}


def test_p3_max_attempts_comes_from_policy():
    outcomes = {}
    policy = ExecutionPolicy(agent=AgentExecutionPolicy(max_attempts=2))
    state, request = _v3_state_at_model(0, outcomes, policy=policy)
    state = _fail_requested(state, request, outcomes, "MODEL_PROVIDER_UNAVAILABLE")
    retry = _next(state, outcomes)
    assert retry.command_type == "RetryActivity"
    state = _resume(_apply(state, retry))
    state = _fail_requested(state, _next(state, outcomes), outcomes, "MODEL_PROVIDER_UNAVAILABLE")
    assert _next(state, outcomes).payload == {
        "failure_code": "MODEL_PROVIDER_UNAVAILABLE",
        "retryable": False,
    }
    # A single allowed attempt never retries.
    single = ExecutionPolicy(agent=AgentExecutionPolicy(max_attempts=1))
    state, request = _v3_state_at_model(0, outcomes, policy=single)
    state = _fail_requested(state, request, outcomes, "MODEL_PROVIDER_UNAVAILABLE")
    assert _next(state, outcomes).command_type == "FailRun"


def test_p3_non_retryable_failure_keeps_run_level_settlement():
    outcomes = {}
    state, request = _v3_state_at_model(0, outcomes)
    state = _fail_requested(state, request, outcomes, "MODEL_RESPONSE_INVALID")
    failure = _next(state, outcomes)
    assert failure.command_type == "FailRun"
    # v3 Agent Runs never turn an Activity failure into a generation bump.
    assert failure.payload == {"failure_code": "MODEL_RESPONSE_INVALID", "retryable": False}


def test_p3_non_retryable_tool_failure_never_bumps_generation():
    state, outcomes, _ = _declared([ro("a")])
    state = _settle(
        state,
        _tool_id(state, 0, 0, "a"),
        outcomes,
        status="failed",
        failure_code="TOOL_EXECUTION_FAILED",
    )
    assert _next(state, outcomes).payload == {
        "failure_code": "TOOL_EXECUTION_FAILED",
        "retryable": False,
    }


def test_p3_v2_planner_keeps_legacy_retryable_settlement():
    state, outcomes = _v3_state_after_model([ro("a")], version=2)
    request = _next(state, outcomes)
    state = _settle(
        state,
        UUID(request.payload["activity_id"]),
        outcomes,
        status="failed",
        failure_code="TOOL_EXECUTION_FAILED",
    )
    assert _next(state, outcomes).payload == {
        "failure_code": "TOOL_EXECUTION_FAILED",
        "retryable": True,
    }


def test_p3_retrieval_timeout_retries_as_next_attempt():
    outcomes = {}
    state = _state()
    request = _next(state, outcomes)
    assert request.payload["activity_type"] == "retrieval.search"
    assert request.payload["attempt"] == 0
    state = _fail_requested(state, request, outcomes, "ACTIVITY_TIMEOUT")
    retry = _next(state, outcomes)
    assert retry.payload["activity_key"] == "retrieval:0"
    state = _resume(_apply(state, retry))
    again = _next(state, outcomes)
    assert again.payload["activity_type"] == "retrieval.search"
    assert again.payload["attempt"] == 1
    assert UUID(again.payload["activity_id"]) == activity_identity(state, "retrieval:0", attempt=1)


def test_p3_native_safe_tool_call_retries_while_siblings_stay_in_flight():
    native = _call("a", recovery_safe=True)
    state, outcomes, _ = _declared([native, ro("b")])
    a, b = _tool_id(state, 0, 0, "a"), _tool_id(state, 0, 1, "b")
    state = _settle(state, a, outcomes, status="failed", failure_code="ACTIVITY_TIMEOUT")
    retry = _next(state, outcomes)
    assert retry.command_type == "RetryActivity"
    assert retry.payload["activity_key"] == "tool:0:0:a"
    assert retry.payload["attempt"] == 1
    state = _apply(state, retry)
    assert state.active_activity_ids == (b,)  # the sibling keeps running
    state = _settle(state, b, outcomes)
    state = _resume(state)
    again = _next(state, outcomes)
    assert again.command_type == "RequestActivity"
    assert again.payload["attempt"] == 1
    assert again.payload["round_index"] == 0
    assert UUID(again.payload["activity_id"]) == activity_identity(state, "tool:0:0:a", attempt=1)
    state = _settle(_apply(state, again), UUID(again.payload["activity_id"]), outcomes)
    following = _next(state, outcomes)
    assert following.payload["activity_type"] == "context.prepare"
    assert following.payload["input_payload"]["round"] == 1


def test_p3_non_native_safe_tool_call_never_auto_retried():
    mcp = _call("m", name="mcp_search")  # no recovery_safe flag: manual_only contract
    state, outcomes, _ = _declared([mcp])
    state = _settle(
        state,
        _tool_id(state, 0, 0, "m"),
        outcomes,
        status="failed",
        failure_code="ACTIVITY_TIMEOUT",
    )
    failure = _next(state, outcomes)
    assert failure.command_type == "FailRun"
    assert failure.payload == {"failure_code": "ACTIVITY_TIMEOUT", "retryable": False}


def test_p3_unknown_tool_outcome_is_never_retried():
    native = _call("a", recovery_safe=True)
    state, outcomes, _ = _declared([native])
    state = _settle(
        state,
        _tool_id(state, 0, 0, "a"),
        outcomes,
        status="unknown",
        failure_code="ACTIVITY_TIMEOUT",
    )
    assert _next(state, outcomes) is None


def test_p3_approved_invocation_retry_reuses_approval_subject():
    arguments = {"key": "value"}
    subject = _subject("w", "write", arguments, _model_zero())
    gated = {
        **write("w"),
        "arguments": arguments,
        "subject": subject.model_dump(mode="json"),
        "recovery_safe": True,
    }
    state, outcomes, _ = _declared([gated])
    state = _decided(state, "tool:0:0:w", "approved")
    first = _next(state, outcomes)
    assert first.payload["subject_digest"] == subject.digest
    state = _fail_requested(state, first, outcomes, "ACTIVITY_TIMEOUT")
    retry = _next(state, outcomes)
    assert retry.command_type == "RetryActivity"
    state = _resume(_apply(state, retry))
    again = _next(state, outcomes)
    # Same subject, same approval: no new approval request.
    assert again.command_type == "RequestActivity"
    assert again.payload["attempt"] == 1
    assert again.payload["subject_digest"] == subject.digest
    assert again.payload["invocation_id"] == str(subject.invocation_id)
    retried_id = activity_identity(state, "tool:0:0:w", attempt=1)
    assert UUID(again.payload["activity_id"]) == retried_id
    # The aggregate's approved-subject rule accepts the retried request.
    assert _apply(state, again).active_activity_ids == (retried_id,)


def test_p3_context_preparation_transient_retries_prepare_as_next_attempt():
    outcomes = {}
    state = _state()
    retrieval = _next(state, outcomes)
    state = _settle(state, UUID(retrieval.payload["activity_id"]), outcomes)
    prepare = _next(state, outcomes)
    assert prepare.payload["activity_type"] == "context.prepare"
    state = _fail_requested(state, prepare, outcomes, "CONTEXT_PREPARATION_TRANSIENT")
    retry = _next(state, outcomes)
    assert retry.command_type == "RetryActivity"
    assert retry.payload == {
        "activity_key": "context:prepare:0:0",
        "failed_activity_id": prepare.payload["activity_id"],
        "attempt": 1,
        "backoff_seconds": 10,
    }
    state = _resume(_apply(state, retry))
    again = _next(state, outcomes)
    assert again.payload["activity_type"] == "context.prepare"
    assert again.payload["attempt"] == 1
    retried_id = activity_identity(state, "context:prepare:0:0", attempt=1)
    assert UUID(again.payload["activity_id"]) == retried_id
    state = _apply(state, again)
    assert _next(state, outcomes) is None  # prepare in flight
    state = _settle(
        state, retried_id, outcomes, {"context_status": "ready", "context_digest": "e" * 64}
    )
    model = _next(state, outcomes)
    assert model.payload["activity_type"] == "model.call"
    assert model.payload["input_payload"]["context_ref"] == f"result://{retried_id}"


def test_p3_context_preparation_non_transient_failure_still_fails_run():
    outcomes = {}
    state = _state()
    retrieval = _next(state, outcomes)
    state = _settle(state, UUID(retrieval.payload["activity_id"]), outcomes)
    prepare = _next(state, outcomes)
    state = _fail_requested(state, prepare, outcomes, "CONTEXT_SOURCE_INVALID")
    failure = _next(state, outcomes)
    assert failure.command_type == "FailRun"
    assert failure.payload == {"failure_code": "CONTEXT_SOURCE_INVALID", "retryable": False}


def test_p3_renewed_call_transient_failure_never_yields_retryable_run_failure():
    arguments = {"key": "original"}
    subject = _subject("w", "write", arguments, _model_zero())
    gated = {
        **write("w", approval=False),
        "arguments": arguments,
        "subject": subject.model_dump(mode="json"),
        "recovery_safe": True,
    }
    state, outcomes, _ = _declared([gated])  # dispatched by the declaration
    original_id = _tool_id(state, 0, 0, "w")
    assert state.active_activity_ids == (original_id,)
    state = _settle(
        state, original_id, outcomes, status="failed", failure_code="TOOL_CONTRACT_CHANGED"
    )
    state = _apply(state, _next(state, outcomes))  # WaitRun(contract_changed)
    refresh_id = uuid4()
    state = _apply(
        state,
        _command(
            state,
            "RefreshToolIntent",
            {
                "refresh_id": str(refresh_id),
                "activity_id": str(original_id),
                "expected_subject_digest": subject.digest,
                "actor_user_id": "user-1",
                "reason": "Reviewed changed contract",
            },
        ),
    )
    renewal = state.tool_intent_refreshes[-1]
    state = _apply(state, _next(state, outcomes))  # tool.intent_refresh
    renewed = _subject("w", "write", arguments, renewal.prepare_activity_id)
    state = _settle(
        state,
        renewal.prepare_activity_id,
        outcomes,
        {"tool_call": {**gated, "subject": renewed.model_dump(mode="json")}},
    )
    execute = _next(state, outcomes)
    assert execute.payload["activity_id"] == str(renewal.replacement_activity_id)
    state = _fail_requested(state, execute, outcomes, "ACTIVITY_TIMEOUT")
    failure = _next(state, outcomes)
    # The replacement identity has no attempts: it neither retries nor falls
    # back to a generation bump.
    assert failure.command_type == "FailRun"
    assert failure.payload == {"failure_code": "ACTIVITY_TIMEOUT", "retryable": False}


@pytest.mark.parametrize("mode", ["on_demand", "off"])
def test_p3_a08_on_demand_has_no_retrieval_zero_and_kb_search_still_exposed(mode):
    policy = ExecutionPolicy(agent=AgentExecutionPolicy(retrieval_mode=mode))
    state = _state(policy=policy)
    first = _next(state, {})
    assert first.command_type == "RequestActivity"
    assert first.payload["activity_type"] in {"context.prepare", "model.call"}
    state, request = _run_to_model(state, {})
    assert request.payload["input_payload"]["allow_tools"] is True
    assert UUID(first.payload["activity_id"]) != activity_identity(state, "retrieval:0")


def test_p3_a08_always_keeps_retrieval_zero_first():
    first = _next(_state(), {})
    assert first.payload["activity_type"] == "retrieval.search"
    assert UUID(first.payload["activity_id"]) == activity_identity(_state(), "retrieval:0")


@pytest.mark.parametrize("mode", ["on_demand", "off"])
def test_p3_ask_family_ignores_retrieval_mode(mode):
    policy = ExecutionPolicy(agent=AgentExecutionPolicy(retrieval_mode=mode))
    value = _manifest(1, RunFamily.ASK)
    state = family_state(
        RunFamily.ASK, policy=policy, definition_pin=value.pin, definition_manifest=value
    )
    first = _next(state, {})
    assert first.payload["activity_type"] == "retrieval.search"


def test_p3_delegated_child_max_rounds_narrows_the_policy_iterations():
    outcomes = {}
    base = _state()
    state = base.model_copy(update={"semantic_payload": {**base.semantic_payload, "max_rounds": 1}})
    state, request = _run_to_model(state, outcomes)
    assert request.payload["input_payload"]["allow_tools"] is True
    state = _settle(
        state, UUID(request.payload["activity_id"]), outcomes, {"tool_calls": [ro("a")]}
    )
    state = _apply(state, _next(state, outcomes))
    state = _settle(state, _tool_id(state, 0, 0, "a"), outcomes)

    state, final = _run_to_model(state, outcomes, round_index=1)

    # One tool round only: round 1 is the final answer without tools.
    assert final.payload["input_payload"]["allow_tools"] is False


def _plan_required_policy(max_iterations=10, threshold=6):
    return ExecutionPolicy(
        agent=AgentExecutionPolicy(
            plan_required=True, plan_threshold_rounds=threshold, max_iterations=max_iterations
        )
    )


def plan_write(call_id):
    return _call(call_id, name="plan_write", group="plan", effect="kernel_state")


def _contracted(name, policy, pack="test"):
    from app.application.execution.tool_catalog import ToolDefinition, policy_definition_fields
    from app.domain.execution.tool_contract import RecordedContract

    return ToolDefinition(
        name=name,
        tool_schema={"type": "function", "function": {"name": name}},
        requires_approval=policy.requires_approval(),
        risk_summary=name,
        **policy_definition_fields(policy),
        contract=RecordedContract(
            name=name,
            pack=pack,
            schema_body={},
            policy=policy,
            binding_revision="1",
            authority_revision="1",
        ),
    )


def _produced(state, round_index=0):
    """A plan call's trusted kernel state: version 1 of this Run's plan."""
    from app.domain.execution.run_plan import new_plan

    plan = new_plan(
        state.run_id, [{"item_id": "a", "title": "A"}], round_index=round_index, previous=None
    )
    return {"kernel_state": {"plan_head": plan.head().model_dump(mode="json")}}


def test_p3_a19_plan_required_round_zero_exposes_only_plan_write_and_read_only():
    from app.application.execution.tool_catalog import CatalogSnapshot
    from app.application.execution.tool_exposure import (
        PLAN_REQUIRED,
        ExposurePlan,
        plan_required_snapshot,
    )
    from app.domain.services.tools.capability_policy import (
        CLARIFICATION_INTERACTIVE,
        EXTERNAL_WRITE,
        PLAN_KERNEL_STATE,
        READ_SAFE,
        WORKSPACE_WRITE,
    )

    # Planner: round 0 (its prepare and model call) carries the override, and
    # so does every later round until a plan version is recorded.
    outcomes = {}
    state = _state(policy=_plan_required_policy())
    prepare = _next(state, outcomes)
    assert prepare.payload["activity_type"] == "context.prepare"
    assert prepare.payload["input_payload"]["exposure_override"] == PLAN_REQUIRED
    state, model = _run_to_model(state, outcomes)
    assert model.payload["input_payload"]["exposure_override"] == PLAN_REQUIRED
    state = _settle(
        state,
        UUID(model.payload["activity_id"]),
        outcomes,
        {"tool_calls": [plan_write("p"), ro("r")]},
    )
    declaration = _next(state, outcomes)
    assert declaration.command_type == "DeclareRoundBatch"
    state = _apply(state, declaration)
    state = _settle(state, _tool_id(state, 0, 0, "p"), outcomes, _produced(state))
    state = _settle(state, _tool_id(state, 0, 1, "r"), outcomes)
    record = _next(state, outcomes)
    assert record.command_type == "RecordPlanVersion"
    state = _apply(state, record)
    assert state.plan_head.version == 1
    state, following = _run_to_model(state, outcomes, round_index=1)
    assert "exposure_override" not in following.payload["input_payload"]

    # Catalog: plan_write and read-only tools only; plan_update, writes and
    # interactive tools wait for round 1.
    full = CatalogSnapshot(
        definitions=(
            _contracted("read_file", READ_SAFE, pack="platform"),
            _contracted("write_file", WORKSPACE_WRITE, pack="platform"),
            _contracted("send_email", EXTERNAL_WRITE, pack="mcp"),
            _contracted("ask_user", CLARIFICATION_INTERACTIVE, pack="platform"),
            _contracted("plan_write", PLAN_KERNEL_STATE, pack="plan"),
            _contracted("plan_update", PLAN_KERNEL_STATE, pack="plan"),
        ),
        fingerprint="f" * 64,
        exposure=ExposurePlan(
            core=("read_file", "write_file", "send_email", "ask_user", "plan_write", "plan_update"),
            deferred_hit=(),
            deferred_catalog=(),
            reason="full",
        ),
    )
    restricted = plan_required_snapshot(full)
    assert restricted.tool_names == ("read_file", "plan_write")
    assert restricted.fingerprint == full.fingerprint
    assert restricted.exposure.reason == "plan_required"
    assert restricted.exposure.core == ("read_file", "plan_write")
    assert restricted.exposure.deferred_catalog == ()
    # A definition without a recorded contract is never exposed under the override.
    bare = full.definitions[0].model_copy(update={"contract": None})
    planner_tool = full.definitions[4]
    assert plan_required_snapshot(
        full.model_copy(update={"definitions": (bare, planner_tool)})
    ).tool_names == ("plan_write",)


def test_p3_plan_gate_is_off_when_plan_write_is_not_in_the_roster(caplog):
    """Final review I2 safety net: without ``plan_write`` (removed by an allow-list,
    or absent from a replayed catalog) the requirement cannot be met, so the round
    keeps its whole exposure, logged and noted publicly -- never read-only forever."""
    from app.application.execution.tool_catalog import CatalogSnapshot
    from app.application.execution.tool_exposure import (
        ExposurePlan,
        plan_required_snapshot,
        public_exposure,
    )
    from app.domain.services.tools.capability_policy import READ_SAFE, WORKSPACE_WRITE

    full = CatalogSnapshot(
        definitions=(
            _contracted("read_file", READ_SAFE, pack="platform"),
            _contracted("write_file", WORKSPACE_WRITE, pack="platform"),
        ),
        fingerprint="f" * 64,
        exposure=ExposurePlan(
            core=("read_file", "write_file"), deferred_hit=(), deferred_catalog=(), reason="full"
        ),
    )
    with caplog.at_level("WARNING"):
        ungated = plan_required_snapshot(full)
    assert ungated.tool_names == ("read_file", "write_file")
    assert ungated.exposure == full.exposure  # plan identity unchanged
    assert public_exposure(ungated.exposure, round_index=0)["plan_gate"] == "unavailable"
    assert "plan_gate" not in public_exposure(full.exposure, round_index=0)
    assert "plan_write is not in the Run's tool roster" in caplog.text
    # A same-named tool of another pack is not the kernel plan tool.
    impostor = _contracted("plan_write", READ_SAFE, pack="mcp")
    spoofed = full.model_copy(update={"definitions": (*full.definitions, impostor)})
    assert plan_required_snapshot(spoofed).tool_names == ("read_file", "write_file", "plan_write")


def _gated_turn(calls, tool_names=("read", "plan_write")):
    outcomes = {}
    state, model = _run_to_model(_state(policy=_plan_required_policy()), outcomes)
    data = {
        "tool_calls": calls,
        "catalog": {"fingerprint": "f" * 64, "tool_names": list(tool_names)},
    }
    return _settle(state, UUID(model.payload["activity_id"]), outcomes, data), outcomes


def test_p3_plan_required_model_must_call_plan_write_in_round_zero():
    update = _call("u", name="plan_update", group="plan", effect="kernel_state")
    for calls in ([], [ro("r")], [update]):
        state, outcomes = _gated_turn(calls)
        failed = _next(state, outcomes)
        assert failed.command_type == "FailRun"
        assert failed.payload == {"failure_code": "MODEL_PLAN_REQUIRED", "retryable": False}
        # Deterministic and terminal: the same state decides the same failure.
        assert _next(state, outcomes) == failed
    state, outcomes = _gated_turn([plan_write("p"), ro("r")])
    assert _next(state, outcomes).command_type == "DeclareRoundBatch"
    # A turn whose catalog had no plan_write (no plan store, replayed or isolated
    # catalog) cannot meet the requirement: it is not enforced.
    state, outcomes = _gated_turn([], tool_names=("read",))
    assert _next(state, outcomes).command_type == "CompleteRun"


def test_p3_plan_required_only_above_threshold_and_before_a_plan_exists():
    from app.domain.execution.run_plan import PlanHead

    for policy in (
        _plan_required_policy(max_iterations=6, threshold=6),
        ExecutionPolicy(agent=AgentExecutionPolicy(max_iterations=10)),
    ):
        outcomes = {}
        state, model = _run_to_model(_state(policy=policy), outcomes)
        assert "exposure_override" not in model.payload["input_payload"]
    # A retried Run keeps its recorded plan: round 0 is not gated again.
    state = _state(policy=_plan_required_policy()).model_copy(
        update={
            "plan_head": PlanHead(plan_id=uuid4(), version=1, digest="d" * 64, created_from_round=0)
        }
    )
    outcomes = {}
    state, model = _run_to_model(state, outcomes)
    assert "exposure_override" not in model.payload["input_payload"]
    state = _settle(state, UUID(model.payload["activity_id"]), outcomes, {"tool_calls": []})
    assert _next(state, outcomes).command_type == "CompleteRun"


def test_p3_plan_required_is_not_enforced_for_v2_pins():
    outcomes = {}
    state = _state(2, policy=_plan_required_policy())
    for _ in range(4):
        request = _next(state, outcomes)
        assert "exposure_override" not in request.payload.get("input_payload", {})
        if request.payload.get("activity_type") == "model.call":
            break
        state = _settle(
            state,
            UUID(request.payload["activity_id"]),
            outcomes,
            {"context_status": "ready", "context_digest": "e" * 64}
            if request.payload["activity_type"] == "context.prepare"
            else None,
        )
    assert request.payload["activity_type"] == "model.call"


GATED_CATALOG = {"fingerprint": "f" * 64, "tool_names": ["read", "plan_write"]}


def test_p3_failed_plan_write_keeps_the_next_round_restricted():
    """Review I1 (bypass reproduction): a plan_write that recorded no version
    does not unlock round 1; the model may retry plan_write there, still restricted."""
    state, outcomes = _gated_turn([plan_write("p")])
    state = _apply(state, _next(state, outcomes))
    # Succeeded with an error tool result (invalid items): no kernel_state plan_head.
    state = _settle(state, _tool_id(state, 0, 0, "p"), outcomes)
    state, following = _run_to_model(state, outcomes, round_index=1)
    assert state.plan_head is None
    assert following.payload["input_payload"]["exposure_override"] == "plan_required"
    model_id = UUID(following.payload["activity_id"])

    skipped_outcomes = dict(outcomes)
    skipped = _settle(
        state, model_id, skipped_outcomes, {"tool_calls": [ro("r")], "catalog": GATED_CATALOG}
    )
    assert _next(skipped, skipped_outcomes).payload == {
        "failure_code": "MODEL_PLAN_REQUIRED",
        "retryable": False,
    }

    retry_outcomes = dict(outcomes)
    retried = _settle(
        state, model_id, retry_outcomes, {"tool_calls": [plan_write("q")], "catalog": GATED_CATALOG}
    )
    assert _next(retried, retry_outcomes).command_type == "DeclareRoundBatch"


def test_p3_plan_versions_are_recorded_only_between_rounds_of_a_running_run():
    """Review M1: plan_head never changes mid-round or after completion."""
    from app.domain.execution.run import InvalidRunTransitionError

    state, outcomes = _gated_turn([plan_write("p"), ro("r")])
    state = _apply(state, _next(state, outcomes))
    plan_call = _tool_id(state, 0, 0, "p")
    state = _settle(state, plan_call, outcomes, _produced(state))
    # Mid-round (another call still active): nothing is recorded.
    assert _next(state, outcomes) is None
    state = _settle(state, _tool_id(state, 0, 1, "r"), outcomes)
    # Round terminal: the version is recorded before the next prepare is requested.
    record = _next(state, outcomes)
    assert record.command_type == "RecordPlanVersion"
    running = _apply(state, record)
    prepare = _next(running, outcomes)
    assert prepare.payload["activity_type"] == "context.prepare"
    assert prepare.payload["input_payload"]["round"] == 1
    # A completed Run refuses any version (the aggregate allows RUNNING only).
    running, model = _run_to_model(running, outcomes, round_index=1)
    running = _settle(running, UUID(model.payload["activity_id"]), outcomes, {"tool_calls": []})
    complete = _next(running, outcomes)
    assert complete.command_type == "CompleteRun"
    done = _apply(running, complete)
    assert done.status == RunStatus.COMPLETED
    with pytest.raises(InvalidRunTransitionError):
        _apply(done, command(done, "RecordPlanVersion", record.payload))


def test_p3_plan_required_lists_only_read_only_deferred_tools():
    """Review M2: a tiered round under the gate lists read-only deferred tools only."""
    from app.application.execution.tool_catalog import CatalogSnapshot
    from app.application.execution.tool_exposure import expose_snapshot, plan_required_snapshot
    from app.domain.services.tools.capability_policy import (
        EXTERNAL_WRITE,
        PLAN_KERNEL_STATE,
        READ_SAFE,
    )
    from app.domain.services.tools.tool_search_tool import TOOL_SEARCH_PACK

    snapshot = CatalogSnapshot(
        definitions=(
            _contracted("tool_search", READ_SAFE, pack=TOOL_SEARCH_PACK),
            _contracted("plan_write", PLAN_KERNEL_STATE, pack="plan"),
            _contracted("mcp__crm__lookup", READ_SAFE, pack="mcp"),
            _contracted("mcp__mail__send", EXTERNAL_WRITE, pack="mcp"),
        ),
        fingerprint="f" * 64,
    )
    tiered = expose_snapshot(snapshot, exposed_hits=(), budget_tokens=100_000, threshold=1)
    assert tiered.exposure.reason == "threshold"
    assert {name for name, _ in tiered.exposure.deferred_catalog} == {
        "mcp__crm__lookup",
        "mcp__mail__send",
    }
    gated = plan_required_snapshot(tiered)
    assert gated.tool_names == ("tool_search", "plan_write")
    assert [name for name, _ in gated.exposure.deferred_catalog] == ["mcp__crm__lookup"]
    assert [name for name, _ in gated.exposure.deferred_packs] == ["mcp__crm__lookup"]
    # Without tool_search nothing deferred is listed (it could not be found).
    unsearchable = tiered.model_copy(update={"definitions": tiered.definitions[1:]})
    assert plan_required_snapshot(unsearchable).exposure.deferred_catalog == ()


def test_p3_gated_tool_search_finds_read_only_deferred_tools_only():
    """Follow-up: while the plan gate is on, tool_search never hits a write tool."""
    import asyncio
    from types import SimpleNamespace

    from app.application.execution.agent_tool_catalog import _assemble_tool_search
    from app.domain.execution.run_plan import PlanHead
    from app.domain.models.tool_policy import ToolDescriptor
    from app.domain.services.tools.capability_policy import (
        EXTERNAL_WRITE,
        PLAN_KERNEL_STATE,
        READ_SAFE,
    )

    def descriptor(name, policy):
        return ToolDescriptor(
            name=name,
            schema={"type": "function", "function": {"name": name, "description": "crm record"}},
            method=lambda **_: None,
            tool_pack="mcp",
            policy=policy,
        )

    pack = SimpleNamespace(
        get_tool_descriptors=lambda: [
            descriptor("mcp__crm__lookup", READ_SAFE),
            descriptor("mcp__crm__update", EXTERNAL_WRITE),
        ]
    )
    plan_pack = SimpleNamespace(
        name="plan", get_tool_descriptors=lambda: [descriptor("plan_write", PLAN_KERNEL_STATE)]
    )

    def hits(state, payload=None, *, packs=None):
        site = SimpleNamespace(
            packs=packs or [pack, plan_pack],
            payload=payload or {},
            context=SimpleNamespace(run=run_execution_context(state)),
        )
        (search,) = asyncio.run(_assemble_tool_search(None, site))
        return [schema["function"]["name"] for schema in search._search("crm record", 8)]

    gated = _state(policy=_plan_required_policy())
    assert hits(gated) == ["mcp__crm__lookup"]
    # Final review I2: without plan_write in the roster the gate is off.
    assert hits(gated, packs=[pack]) == ["mcp__crm__lookup", "mcp__crm__update"]
    planned = gated.model_copy(
        update={
            "plan_head": PlanHead(plan_id=uuid4(), version=1, digest="d" * 64, created_from_round=0)
        }
    )
    assert hits(planned) == ["mcp__crm__lookup", "mcp__crm__update"]
    # A delegated child whose narrowed rounds are within the threshold is not gated.
    assert hits(gated, {"_delegation": {"max_rounds": 3}}) == [
        "mcp__crm__lookup",
        "mcp__crm__update",
    ]
    # v2 pins never gate.
    assert hits(_state(2, policy=_plan_required_policy())) == [
        "mcp__crm__lookup",
        "mcp__crm__update",
    ]


# --- P3-11 loaded skills ride on every later request of the Run ---------------


def test_p3_skill_load_kernel_state_reaches_every_later_round_request():
    loaded = {
        "skill_id": "sk-second",
        "content_digest": "d" * 64,
        "allowed_tools": ["read"],
    }
    outcomes = {}
    state, model = _run_to_model(_state(), outcomes)
    # No skill loaded yet: requests are unchanged (no empty key).
    assert "loaded_skills" not in model.payload["input_payload"]
    state = _settle(
        state,
        UUID(model.payload["activity_id"]),
        outcomes,
        {"tool_calls": [_call("s", name="skill_load"), ro("r")]},
    )
    state = _apply(state, _next(state, outcomes))
    state = _settle(
        state, _tool_id(state, 0, 0, "s"), outcomes, {"kernel_state": {"skill_loaded": loaded}}
    )
    # A tool result that only claims kernel state in its data never counts.
    state = _settle(state, _tool_id(state, 0, 1, "r"), outcomes, {"skill_loaded": loaded})
    prepare = _next(state, outcomes)
    assert prepare.payload["activity_type"] == "context.prepare"
    assert prepare.payload["input_payload"]["loaded_skills"] == [loaded]
    state, following = _run_to_model(state, outcomes, round_index=1)
    assert following.payload["input_payload"]["loaded_skills"] == [loaded]
    state = _settle(
        state, UUID(following.payload["activity_id"]), outcomes, {"tool_calls": [ro("x")]}
    )
    declaration = _next(state, outcomes)
    assert declaration.command_type == "DeclareRoundBatch"
    calls = declaration.payload["calls"]
    assert calls
    assert all(call["input_payload"]["loaded_skills"] == [loaded] for call in calls)


def test_p3_changed_loaded_skill_fails_the_run_typed_without_retry_loop():
    outcomes = {}
    state = _state()
    while True:
        request = _next(state, outcomes)
        if request.payload["activity_type"] == "context.prepare":
            break
        state = _settle(state, UUID(request.payload["activity_id"]), outcomes)
    state = _settle(
        state,
        UUID(request.payload["activity_id"]),
        outcomes,
        status="failed",
        failure_code="CONTEXT_RESOURCE_VERSION_CHANGED",
    )
    failed = _next(state, outcomes)
    assert failed.command_type == "FailRun"
    assert failed.payload == {
        "failure_code": "CONTEXT_RESOURCE_VERSION_CHANGED",
        "retryable": False,
    }


def test_p3_plan_gated_round_that_only_loads_a_skill_stays_gated_then_plans():
    from app.application.execution.tool_exposure import PLAN_REQUIRED

    loaded = {"skill_id": "sk-2", "content_digest": "d" * 64, "allowed_tools": ["read"]}
    state, outcomes = _gated_turn(
        [_call("s", name="skill_load")], tool_names=("read", "plan_write", "skill_load")
    )
    # Not a skipped plan: the round only prepares (loads a skill).
    declaration = _next(state, outcomes)
    assert declaration.command_type == "DeclareRoundBatch"
    state = _apply(state, declaration)
    state = _settle(
        state, _tool_id(state, 0, 0, "s"), outcomes, {"kernel_state": {"skill_loaded": loaded}}
    )
    state, model = _run_to_model(state, outcomes, round_index=1)
    # Round 1 is still gated (no plan yet) and carries the loaded skill.
    assert model.payload["input_payload"]["exposure_override"] == PLAN_REQUIRED
    assert model.payload["input_payload"]["loaded_skills"] == [loaded]
    state = _settle(
        state,
        UUID(model.payload["activity_id"]),
        outcomes,
        {
            "tool_calls": [plan_write("p")],
            "catalog": {"fingerprint": "f" * 64, "tool_names": ["read", "plan_write"]},
        },
    )
    state = _apply(state, _next(state, outcomes))
    state = _settle(state, _tool_id(state, 1, 0, "p"), outcomes, _produced(state, round_index=1))
    record = _next(state, outcomes)
    assert record.command_type == "RecordPlanVersion"
    state = _apply(state, record)
    state, following = _run_to_model(state, outcomes, round_index=2)
    assert "exposure_override" not in following.payload["input_payload"]
    assert following.payload["input_payload"]["loaded_skills"] == [loaded]


def test_p3_plan_gated_round_with_any_other_call_is_still_a_skipped_plan():
    state, outcomes = _gated_turn(
        [_call("s", name="skill_load"), ro("r")], tool_names=("read", "plan_write", "skill_load")
    )
    failed = _next(state, outcomes)
    assert failed.payload == {"failure_code": "MODEL_PLAN_REQUIRED", "retryable": False}
