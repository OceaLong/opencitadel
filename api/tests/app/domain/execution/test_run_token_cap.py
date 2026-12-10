"""P3-07: Run-level token cap and child-Run budget fractions."""

from __future__ import annotations

from uuid import NAMESPACE_URL, UUID, uuid5

from app.application.execution.activities.child_run import backfill_for_child_failure
from app.application.execution.activities.model_call import _charged_usage
from app.domain.execution.commands import RegisteredCommand
from app.domain.execution.run import RunAggregate
from app.domain.execution.run_budget import (
    DELEGATION_BUDGET_INVALID,
    child_token_cap,
    effective_max_rounds,
    effective_run_token_cap,
    validate_budget_fraction,
)
from app.domain.runtime_policy import AgentExecutionPolicy, ExecutionPolicy
from app.infrastructure.external.llm.base_llm import normalize_usage
from tests.app.application.execution.test_agent_v3_decisions import (
    _apply,
    _next,
    _run_to_model,
    _settle,
    _state,
)

CALL = UUID(int=4242)
_READ = {
    "call_id": "r",
    "name": "read",
    "arguments": {"q": "r"},
    "requires_approval": False,
    "risk_summary": "Run read",
    "activity_type": "tool.call",
    "concurrency_group": "none",
    "effect": "read_only",
}


def _metering(state, phase, *, call=CALL):
    return RegisteredCommand(
        command_id=uuid5(NAMESPACE_URL, f"usage:{call}:{phase}:{state.stream_version}"),
        command_type="RecordModelUsage",
        command_schema_version=1,
        run_id=state.run_id,
        expected_stream_version=None,
        payload={"call_identity": str(call), "phase": phase},
    )


def _complete(state, activity, decision_data, *, index=1):
    return _apply(
        state,
        RegisteredCommand(
            command_id=uuid5(NAMESPACE_URL, f"complete:{activity}:{index}"),
            command_type="CompleteActivity",
            command_schema_version=2,
            run_id=state.run_id,
            expected_stream_version=None,
            payload={
                "activity_id": str(activity),
                "generation": 0,
                "result_ref": "r",
                "result_summary": "s",
                "decision_data": decision_data,
            },
        ),
    )


def _requested_model_call(policy=None):
    outcomes: dict = {}
    state, request = _run_to_model(_state(policy=policy), outcomes)
    state = _apply(state, request)
    return state, UUID(request.payload["activity_id"]), outcomes


def test_p3_usage_total_accrues_from_the_settled_model_call_only():
    state, model, _ = _requested_model_call()
    data = {"tool_calls": [], "usage_tokens": 1500}
    settled = _complete(state, model, data)
    # The model call's own completion charges the cap (RunUsageAccrued).
    assert settled.usage_total == 1500
    # ModelUsageRecorded stays metering only: no double count.
    metered = _apply(settled, _metering(settled, "dispatch"))
    metered = _apply(metered, _metering(metered, "settlement"))
    assert metered.usage_total == 1500
    aggregate = RunAggregate()
    assert aggregate.command_registry.latest_version("RecordModelUsage") == 1
    assert aggregate.event_registry.latest_version("RunUsageAccrued") == 1


def test_p3_usage_never_leaves_internal_payloads():
    state, model, _ = _requested_model_call()
    from app.domain.execution.commands import CommandEnvelope

    aggregate = RunAggregate()
    decided = aggregate.decide(
        state,
        CommandEnvelope(
            command_id=UUID(int=1),
            command_type="CompleteActivity",
            command_schema_version=2,
            stream_type="run",
            stream_id=str(state.run_id),
            expected_stream_version=None,
            owner_user_id=state.owner_user_id,
            team_id=state.team_id,
            correlation_id=state.correlation_id,
            causation_id=None,
            issued_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
            payload={
                "activity_id": str(model),
                "generation": 0,
                "result_ref": "r",
                "decision_data": {"usage_tokens": 7, "usage_estimated": True},
            },
        ),
    )
    accrued = [event for event in decided.events if event.event_type == "RunUsageAccrued"]
    assert accrued[0].public_payload == {"activity_id": str(model)}
    assert accrued[0].internal_payload == {
        "usage_tokens": 7,
        "source": "model_call",
        "estimated": True,
    }


def test_p3_non_model_activity_usage_claims_are_ignored():
    state, model, outcomes = _requested_model_call()
    data = {"tool_calls": [_READ], "usage_tokens": 10}
    state = _complete(state, model, data)
    outcomes[model] = data
    declaration = _next(state, outcomes)
    state = _apply(state, declaration)
    tool = UUID(declaration.payload["calls"][0]["activity_id"])
    # A tool.call cannot charge (or discharge) the cap, whatever it reports.
    state = _complete(state, tool, {"usage_tokens": 999}, index=2)
    assert state.usage_total == 10


def test_p3_charged_usage_is_provider_total_else_a_conservative_estimate():
    reported = normalize_usage({"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 130})
    # Native total disagrees: the larger counts.
    assert _charged_usage({"_usage": reported}, messages=[], prepared=None, content="x") == {
        "usage_tokens": 130
    }

    class _Prepared:
        estimated_tokens = 900
        output_tokens = 4096

    missing = _charged_usage({}, messages=[], prepared=_Prepared(), content="hello")
    assert missing == {"usage_tokens": 900 + 4096, "usage_estimated": True}
    unprepared = _charged_usage(
        {}, messages=[{"role": "user", "content": "a" * 400}], prepared=None, content="b" * 40
    )
    assert unprepared["usage_estimated"] is True
    assert unprepared["usage_tokens"] >= 100 + 10


def test_p3_cap_does_not_wait_for_published_usage():
    policy = ExecutionPolicy(agent=AgentExecutionPolicy(retrieval_mode="off", run_token_cap=1000))
    state, model, outcomes = _requested_model_call(policy)
    calls = [
        {
            "call_id": "r",
            "name": "read",
            "arguments": {"q": "r"},
            "requires_approval": False,
            "risk_summary": "Run read",
            "activity_type": "tool.call",
            "concurrency_group": "none",
            "effect": "read_only",
        }
    ]
    data = {"tool_calls": calls, "usage_tokens": 1001}
    state = _complete(state, model, data)
    outcomes[model] = data
    declaration = _next(state, outcomes)
    state = _apply(state, declaration)
    tool = UUID(declaration.payload["calls"][0]["activity_id"])
    state = _settle(state, tool, outcomes, {})
    # No ModelUsageRecorded was ever published; the completion alone stops the Run.
    failed = _next(state, outcomes)
    assert failed.command_type == "FailRun"
    assert failed.payload["failure_code"] == "RUN_TOKEN_CAP_EXCEEDED"


def test_p3_a17_child_cap_is_parent_times_fraction_and_exhaustion_typed():
    assert child_token_cap(parent_cap=2_000_000, fraction=0.25) == 500_000
    # The child gets a share of what the parent has left, never more.
    assert child_token_cap(parent_cap=2_000_000, fraction=0.5, parent_used=1_000_000) == 500_000
    assert child_token_cap(parent_cap=1000, fraction=1.0, parent_used=5000) == 0
    child_run_id = UUID(int=77)
    result = backfill_for_child_failure("RUN_TOKEN_CAP_EXCEEDED", child_run_id)
    assert result == {
        "success": False,
        "failure_kind": "BUDGET_EXHAUSTED",
        "data": {"child_run_id": str(child_run_id)},
    }
    other = backfill_for_child_failure("TOOL_FAILED", child_run_id)
    assert other["failure_kind"] == "CHILD_RUN_FAILED"


def test_p3_review_budget_fraction_zero_over_one_or_sum_over_one_typed_invalid():
    for frac, started in ((0, ()), (1.5, ()), (0.5, (0.6,)), (True, ()), ("0.5", ())):
        assert validate_budget_fraction(frac, started, default=0.25) == DELEGATION_BUDGET_INVALID
    assert validate_budget_fraction(None, (), default=0.25) == 0.25
    assert validate_budget_fraction(0.1, (0.6, 0.3), default=0.25) == 0.1  # float sum == 1
    assert validate_budget_fraction(None, (0.25, 0.25, 0.25), default=0.25) == 0.25
    assert validate_budget_fraction(None, (0.25,) * 4, default=0.25) == DELEGATION_BUDGET_INVALID


def test_p3_effective_cap_and_rounds_only_narrow_the_policy():
    assert effective_run_token_cap({}, 2_000_000) == 2_000_000
    assert effective_run_token_cap({"run_token_cap": 500}, 2_000_000) == 500
    assert effective_run_token_cap({"run_token_cap": 9_000_000}, 2_000_000) == 2_000_000
    assert effective_run_token_cap({"run_token_cap": "9"}, 2_000_000) == 2_000_000
    assert effective_max_rounds({}, 12) == 12
    assert effective_max_rounds({"max_rounds": 3}, 12) == 3
    assert effective_max_rounds({"max_rounds": 50}, 12) == 12
    assert effective_max_rounds({"max_rounds": 0}, 12) == 12


def _second_round(state, outcomes):
    """Round 0 (one read call) done; the planner is about to start round 1."""
    state, request = _run_to_model(state, outcomes)
    calls = [
        {
            "call_id": "r",
            "name": "read",
            "arguments": {"q": "r"},
            "requires_approval": False,
            "risk_summary": "Run read",
            "activity_type": "tool.call",
            "concurrency_group": "none",
            "effect": "read_only",
        }
    ]
    state = _settle(state, UUID(request.payload["activity_id"]), outcomes, {"tool_calls": calls})
    declaration = _next(state, outcomes)
    state = _apply(state, declaration)
    tool = UUID(declaration.payload["calls"][0]["activity_id"])
    return _settle(state, tool, outcomes, {})


def test_p3_run_exceeding_cap_fails_with_run_token_cap_exceeded():
    policy = ExecutionPolicy(agent=AgentExecutionPolicy(retrieval_mode="off", run_token_cap=1000))
    outcomes: dict = {}
    state = _second_round(_state(policy=policy), outcomes)

    at_cap = state.model_copy(update={"usage_total": 1000})
    following = _next(at_cap, outcomes)
    assert following.payload["activity_type"] == "context.prepare"  # not over: continue

    over = state.model_copy(update={"usage_total": 1001})
    failed = _next(over, outcomes)
    assert failed.command_type == "FailRun"
    assert failed.payload == {"failure_code": "RUN_TOKEN_CAP_EXCEEDED", "retryable": False}

    # A delegated child's frozen cap is stricter than the policy's.
    child = state.model_copy(
        update={
            "usage_total": 600,
            "semantic_payload": {**state.semantic_payload, "run_token_cap": 500},
        }
    )
    assert _next(child, outcomes).payload["failure_code"] == "RUN_TOKEN_CAP_EXCEEDED"


def test_p3_unprepared_estimate_covers_the_requested_max_output():
    messages = [{"role": "user", "content": "a" * 400}]
    # Hidden reasoning: the requested max_tokens bounds the output, not the visible text.
    charged = _charged_usage({}, messages=messages, prepared=None, content="b", max_output=8000)
    assert charged == {"usage_tokens": 100 + 8000, "usage_estimated": True}
    # Unknown max_tokens: the visible output estimate.
    visible = _charged_usage({}, messages=messages, prepared=None, content="b" * 400)
    assert visible == {"usage_tokens": 100 + 101, "usage_estimated": True}


def test_p3_reported_total_never_below_the_visible_output():
    tiny = normalize_usage({"prompt_tokens": 0, "completion_tokens": 1, "total_tokens": 1})
    charged = _charged_usage({"_usage": tiny}, messages=[], prepared=None, content="c" * 4000)
    assert charged == {"usage_tokens": 1001, "usage_estimated": True}

    from app.application.execution.activities.context_compact import _summary_usage

    summary = _summary_usage({"_usage": tiny, "content": "d" * 800}, None, None)
    assert summary == {"usage_tokens": 201, "usage_estimated": True}
