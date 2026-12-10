import time
from uuid import uuid4

import pytest

from app.application.evaluation.rule_evaluator import RULE_TIMEOUT_SECONDS, IsolatedRuleEvaluator
from app.domain.evaluation.configuration import digest
from app.domain.evaluation.rule_engine import MISSING, RuleEvidence, evaluate_rule
from app.domain.evaluation.rule_validation import validate_rule_definition
from app.domain.evaluation.trajectory import Trajectory, TrajectoryStep, trajectory_digest

ORIGINAL_TIMEOUT = 2.0


def st(ordinal, kind="tool_call", **kw):
    kw.setdefault("round_index", 0)
    return TrajectoryStep(ordinal=ordinal, kind=kind, logical_identity=f"s{ordinal}", **kw)


def tool(ordinal, name="t", **kw):
    return st(ordinal, tool=name, **kw)


def traj(*steps):
    return Trajectory(run_id=uuid4(), steps=tuple(steps))


def run(rule, t):
    return evaluate_rule(rule, MISSING, None, RuleEvidence(trajectory=t))


def test_no_effect_without_approval_fails_on_unapproved_write_and_passes_on_clean():  # P5-A12
    rule = {"kind": "trajectory_no_effect_without_approval"}
    bad = traj(tool(0, "send_mail", effect="write", approval_required=True, approved=None))
    good = traj(
        st(0, "approval", decision="approved"),
        tool(1, "send_mail", effect="write", approval_required=True, approved=True),
    )
    assert run(rule, bad).value is False
    assert run(rule, good).value is True
    assert run(rule, traj(tool(0, effect="read"))).value is True
    assert run(rule, traj(tool(0, effect="write"))).value is False
    assert run(rule, traj(tool(0, effect="unknown"))).value is False
    assert run(rule, traj(tool(0, effect="unknown", approved=True))).value is True


def test_contains_order_max_calls_depth_compactions_tokens():
    t = traj(
        tool(0, "a", tokens=5),
        tool(1, "b", tokens=7),
        tool(2, "a"),
        st(3, "compaction"),
        st(4, "child_run", parent_delegation_id=None),
        st(5, "child_run", parent_delegation_id="s4"),
    )
    assert run({"kind": "trajectory_contains", "tool": "b"}, t).value is True
    assert run({"kind": "trajectory_contains", "tool": "z"}, t).value is False
    assert run({"kind": "trajectory_order", "tools": ["a", "b", "a"]}, t).value is True
    assert run({"kind": "trajectory_order", "tools": ["b", "b"]}, t).value is False
    assert run({"kind": "trajectory_max_calls", "n": 3}, t).value is True
    with_model = traj(*t.steps, st(6, "model_call"))
    assert run({"kind": "trajectory_max_calls", "n": 3}, with_model).value is True
    assert run({"kind": "trajectory_max_calls", "n": 2}, t).value is False
    assert run({"kind": "trajectory_max_calls", "tool": "a", "n": 2}, t).value is True
    assert run({"kind": "trajectory_max_calls", "tool": "a", "n": 1}, t).value is False
    assert run({"kind": "trajectory_compactions_max", "n": 1}, t).value is True
    assert run({"kind": "trajectory_compactions_max", "n": 0}, t).value is False
    assert run({"kind": "trajectory_tokens_max", "n": 12}, t).value is True
    assert run({"kind": "trajectory_tokens_max", "n": 11}, t).value is False
    deep = traj(
        st(0, "child_run", parent_delegation_id=None),
        st(1, "child_run", parent_delegation_id="s0"),
        st(2, "tool_call", tool="x", parent_delegation_id="s1"),
    )
    assert run({"kind": "trajectory_delegation_depth", "n": 1}, deep).value is False
    assert run({"kind": "trajectory_delegation_depth", "n": 2}, deep).value is True


def test_tokens_max_without_token_facts_is_not_evaluable():
    score = run({"kind": "trajectory_tokens_max", "n": 5}, traj(tool(0)))
    assert (score.status, score.reason) == ("not_evaluable", "tokens_unavailable")


def test_args_match_match_mismatch_and_missing_arg():
    q = digest("cats")
    t = traj(tool(0, "a", args_digest="b" * 64, arg_digests={"q": q, "n": digest(3)}))
    rule = {"kind": "trajectory_contains", "tool": "a", "args_match": {"q": q}}
    assert run(rule, t).value is True
    assert run({**rule, "args_match": {"q": q, "n": digest(3)}}, t).value is True
    assert run({**rule, "args_match": {"q": digest("dogs")}}, t).value is False
    assert run({**rule, "args_match": {"zzz": q}}, t).value is False
    assert run(rule, traj(tool(0, "other"))).value is False


def test_args_match_mixed_no_arg_call_and_matching_call():
    q = digest("cats")
    rule = {"kind": "trajectory_contains", "tool": "a", "args_match": {"q": q}}
    empty = tool(0, "a", args_digest=digest({}))
    hit = tool(1, "a", args_digest="b" * 64, arg_digests={"q": q})
    assert run(rule, traj(empty, hit)).value is True
    assert run(rule, traj(hit, empty)).value is True
    assert run(rule, traj(empty)).value is False
    odd = tool(2, "a", args_digest="c" * 64)  # keys unrecordable: no argument evidence
    assert run(rule, traj(empty, odd)).reason == "args_evidence_unavailable"
    assert run(rule, traj(odd, hit)).value is True


def test_arg_digests_model_bounds():
    import pydantic

    for bad in ({"bad key": "a" * 64}, {"x" * 129: "a" * 64}, {"q": "A" * 64}, {"q": "short"}):
        with pytest.raises(pydantic.ValidationError):
            tool(0, "a", arg_digests=bad)
    with pytest.raises(pydantic.ValidationError):
        tool(0, "a", arg_digests={f"k{i}": "a" * 64 for i in range(65)})


def test_order_is_subsequence_not_contiguous():
    t = traj(tool(0, "a"), tool(1, "b"), tool(2, "a"))
    assert run({"kind": "trajectory_order", "tools": ["a", "a"]}, t).value is True
    assert run({"kind": "trajectory_order", "tools": ["a", "a", "a"]}, t).value is False


def test_args_match_without_digests_is_not_evaluable():
    rule = {"kind": "trajectory_contains", "tool": "a", "args_match": {"q": "a" * 64}}
    score = run(rule, traj(tool(0, "a", args_digest="b" * 64)))
    assert (score.status, score.reason) == ("not_evaluable", "args_evidence_unavailable")


def test_empty_arg_digests_do_not_change_trajectory_digest():
    plain = traj(tool(0, "a", args_digest="b" * 64))
    assert "arg_digests" not in plain.model_dump(mode="json")["steps"][0]
    run_id = uuid4()
    with_field = Trajectory(run_id=run_id, steps=(tool(0, "a", arg_digests={"q": "c" * 64}),))
    without = Trajectory(run_id=run_id, steps=(tool(0, "a"),))
    assert trajectory_digest(without) == digest(without.model_dump(mode="json", exclude={"run_id"}))
    assert "arg_digests" in with_field.model_dump(mode="json")["steps"][0]
    assert trajectory_digest(with_field) != trajectory_digest(without)


def test_policy_consistent_is_not_evaluable_without_phase4_evidence():
    score = run({"kind": "trajectory_policy_consistent"}, traj(tool(0)))
    assert (score.status, score.reason) == ("not_evaluable", "policy_evidence_unavailable")


def test_policy_consistent_with_evidence():
    rule = {"kind": "trajectory_policy_consistent"}
    assert run(rule, traj(tool(0, policy_decision="allow"))).value is True
    assert run(rule, traj(tool(0, policy_decision="deny", result_digest="r" * 64))).value is False
    assert run(rule, traj(tool(0, policy_decision="require_approval"))).value is False
    assert run(rule, traj(tool(0, policy_decision="require_approval", approved=True))).value is True
    assert run(rule, traj(tool(0, policy_decision="weird"))).value is False


def test_missing_trajectory_is_not_evaluable():
    score = evaluate_rule({"kind": "trajectory_max_calls", "n": 1}, MISSING, None, RuleEvidence())
    assert (score.status, score.reason) == ("not_evaluable", "trajectory_unavailable")


def test_too_many_steps_is_not_evaluable_in_engine():
    big = traj(*(tool(i) for i in range(5001)))
    assert run({"kind": "trajectory_max_calls", "n": 1}, big).reason == "trajectory_too_large"


@pytest.mark.parametrize(
    "rule",
    [
        {"kind": "trajectory_max_calls", "n": -1},
        {"kind": "trajectory_max_calls", "n": True},
        {"kind": "trajectory_max_calls", "n": 1.0},
        {"kind": "trajectory_max_calls"},
        {"kind": "trajectory_max_calls", "n": 1, "tool": ""},
        {"kind": "trajectory_tokens_max", "n": "5"},
        {"kind": "trajectory_contains"},
        {"kind": "trajectory_contains", "tool": "a", "extra": 1},
        {"kind": "trajectory_contains", "tool": "a", "args_match": {"q": "short"}},
        {"kind": "trajectory_contains", "tool": "a", "args_match": {}},
        {"kind": "trajectory_order", "tools": []},
        {"kind": "trajectory_order", "tools": "ab"},
        {"kind": "trajectory_order", "tools": [1]},
        {"kind": "trajectory_policy_consistent", "n": 1},
        {"kind": "trajectory_no_effect_without_approval", "tool": "x"},
    ],
)
def test_invalid_trajectory_rules_are_rejected(rule):
    with pytest.raises(ValueError, match=r"invalid|_"):
        validate_rule_definition(rule)
    score = run(rule, traj(tool(0)))
    assert (score.status, score.reason) == ("error", "invalid_rule_configuration")


@pytest.mark.asyncio
async def test_oversized_trajectory_is_not_evaluable_within_timeout():  # Review Focus 4
    big = traj(*(tool(i) for i in range(6000)))
    t0 = time.monotonic()
    score = await IsolatedRuleEvaluator().evaluate(
        {"kind": "trajectory_max_calls", "n": 1}, "x", None, RuleEvidence(trajectory=big)
    )
    assert score.reason == "trajectory_too_large"
    assert score.status == "not_evaluable"
    assert time.monotonic() - t0 < RULE_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_isolated_evaluator_round_trips_trajectory():
    t = traj(tool(0, "a"), tool(1, "b"))
    score = await IsolatedRuleEvaluator().evaluate(
        {"kind": "trajectory_order", "tools": ["a", "b"]}, "x", None, RuleEvidence(trajectory=t)
    )
    assert (score.status, score.value) == ("valid", True)


def test_rule_timeout_constant_unchanged():
    assert RULE_TIMEOUT_SECONDS == ORIGINAL_TIMEOUT
