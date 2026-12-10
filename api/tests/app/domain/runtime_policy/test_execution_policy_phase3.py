import pytest
from pydantic import ValidationError

from app.domain.runtime_policy import (
    AgentExecutionPolicy,
    ExecutionPolicy,
    OperationsPolicy,
)
from app.domain.runtime_policy.execution import AgentDelegationPolicy


def test_p3_agent_policy_defaults_and_ranges() -> None:
    policy = ExecutionPolicy()
    a = policy.agent
    assert (a.parallel_tool_calls, a.max_tool_calls_per_round, a.retrieval_mode) == (
        4,
        16,
        "on_demand",
    )
    assert (
        a.plan_required,
        a.plan_threshold_rounds,
        a.tool_schema_budget_tokens,
        a.tool_search_threshold,
    ) == (False, 6, 8192, 12)
    assert (
        a.code_tool_callbacks_max,
        a.run_token_cap,
        a.max_attempts,
        a.stream_reasoning_summary,
    ) == (50, 2_000_000, 3, False)
    assert (
        a.delegation.max_depth,
        a.delegation.max_fanout,
        a.delegation.default_budget_fraction,
    ) == (1, 4, 0.25)
    assert policy.memory.recall_mode == "always"
    with pytest.raises(ValidationError):
        AgentExecutionPolicy(parallel_tool_calls=9)
    with pytest.raises(ValidationError):
        AgentDelegationPolicy(max_depth=3)
    assert OperationsPolicy().delegation.auto_approve_read_only is False
