import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.domain.evaluation.trajectory import (
    Trajectory,
    TrajectoryStep,
    compactions,
    delegation_depth,
    redacted_summary,
    total_tokens,
    trajectory_digest,
)

RUN = uuid4()


def step(ordinal, kind="tool_call", identity=None, **kw):
    kw.setdefault("round_index", 0)
    return TrajectoryStep(
        ordinal=ordinal, kind=kind, logical_identity=identity or f"s{ordinal}", **kw
    )


def test_digest_is_order_sensitive_and_timestamp_free():
    a, b = step(0, tool="x"), step(1, tool="y")
    t1 = Trajectory(run_id=RUN, steps=(a, b))
    t2 = Trajectory(run_id=RUN, steps=(a, b))
    assert trajectory_digest(t1) == trajectory_digest(t2)
    assert trajectory_digest(t1) != trajectory_digest(Trajectory(run_id=RUN, steps=(b, a)))
    assert "time" not in json.dumps(t1.model_dump(mode="json")).lower()


def test_redacted_summary_has_no_raw_fields():
    with pytest.raises(ValidationError):
        step(0, raw_args="SECRET-ARGS")
    s = step(0, tool="search", args_digest="a" * 64, result_digest="b" * 64, decision="approved")
    out = redacted_summary(Trajectory(run_id=RUN, steps=(s,)))
    assert out == [
        {
            "kind": "tool_call",
            "tool": "search",
            "args_digest": "a" * 16,
            "result_digest": "b" * 16,
            "decision": "approved",
            "round_index": 0,
        }
    ]
    assert (
        len(
            redacted_summary(
                Trajectory(run_id=RUN, steps=tuple(step(i) for i in range(5))), max_steps=2
            )
        )
        == 2
    )


def test_delegation_depth_follows_parent_delegation_id():
    t = Trajectory(
        run_id=RUN,
        steps=(
            step(0, "child_run", "d1"),
            step(1, "tool_call", parent_delegation_id="d1"),
            step(2, "child_run", "d2", parent_delegation_id="d1"),
            step(3, "model_call", parent_delegation_id="d2"),
        ),
    )
    assert delegation_depth(t) == 2
    assert delegation_depth(Trajectory(run_id=RUN, steps=(step(0),))) == 0


def test_compactions_tokens_and_new_decisions():
    t = Trajectory(
        run_id=RUN,
        steps=(
            step(0, "compaction"),
            step(1, "model_call", tokens=5),
            step(2, "approval", decision="declined_with_feedback"),
            step(3, "approval", decision="expired"),
        ),
    )
    assert compactions(t) == 1
    assert total_tokens(t) == 5
    assert total_tokens(Trajectory(run_id=RUN, steps=(step(0),))) is None
