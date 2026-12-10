import json
from uuid import uuid4

import pytest

from app.domain.evaluation.configuration import digest
from app.domain.evaluation.judge_protocol import validate_output, validate_pairwise_output
from app.domain.evaluation.pairwise import (
    PairwiseResult,
    canonical_preference,
    pairwise_subject_digest,
    pairwise_win_rate,
    presentation_swapped,
)
from app.domain.evaluation.rubric import RubricDefinition, RubricVersion


def _results(*preferences):
    batch, case, a, b = uuid4(), uuid4(), uuid4(), uuid4()
    return [
        PairwiseResult(
            id=uuid4(),
            batch_id=batch,
            case_revision_id=case,
            config_a=a,
            config_b=b,
            preference=preference,
            reason="because",
            judge_run_id=uuid4(),
            evaluation_revision=index + 1,
        )
        for index, preference in enumerate(preferences)
    ]


def test_bootstrap_interval_is_deterministic_for_seed():
    rs = _results("a", "a", "a", "a", "a", "a", "b", "b", "b", "tie")
    s1 = pairwise_win_rate(rs, seed=7)
    assert s1 == pairwise_win_rate(rs, seed=7)
    assert s1.ci_low <= s1.rate <= s1.ci_high
    assert (s1.wins, s1.losses, s1.ties) == (6, 3, 1)
    # A tie counts as half a win for config_a.
    assert s1.rate == pytest.approx(6.5 / 10)
    assert 0 <= s1.ci_low < s1.ci_high <= 1
    other = pairwise_win_rate(rs, seed=8)
    assert other.rate == s1.rate


def test_zero_results_summarize_without_division():
    summary = pairwise_win_rate([], seed=3)
    assert (summary.wins, summary.losses, summary.ties) == (0, 0, 0)
    assert summary.rate is summary.ci_low is summary.ci_high is None


def test_single_result_interval_collapses_to_rate():
    for preference, rate in (("a", 1.0), ("tie", 0.5), ("b", 0.0)):
        summary = pairwise_win_rate(_results(preference), seed=4)
        assert summary.rate == summary.ci_low == summary.ci_high == rate


def test_unanimous_results_have_degenerate_interval():
    summary = pairwise_win_rate(_results("b", "b", "b"), seed=1, resamples=50)
    assert (summary.rate, summary.ci_low, summary.ci_high) == (0.0, 0.0, 0.0)


def test_presentation_order_is_seeded_and_preference_is_canonical():
    case, a, b = uuid4(), uuid4(), uuid4()
    orders = {presentation_swapped(seed, case, a, b, 0) for seed in range(32)}
    assert orders == {True, False}
    assert presentation_swapped(5, case, a, b, 0) == presentation_swapped(5, case, a, b, 0)
    # Presented (B, A): the judge's "a" is config_b.
    assert canonical_preference("a", True) == "b"
    assert canonical_preference("b", True) == "a"
    assert canonical_preference("tie", True) == "tie"
    assert canonical_preference("a", False) == "a"


def _envelope(score, *, name="preference", status="complete", reason="A is right"):
    return json.dumps(
        {
            "status": status,
            "dimensions": [{"name": name, "score": score, "reason": reason, "evidence": []}],
            "unavailable_reason": None if status == "complete" else "missing",
        }
    )


@pytest.mark.parametrize(
    ("score", "expected"), [(0, "a"), (1, "a"), (2, "tie"), (3, "b"), (4, "b")]
)
def test_pairwise_output_maps_five_point_scale(score, expected):
    judgement = validate_pairwise_output(_envelope(score))
    assert (judgement.preference, judgement.reason) == (expected, "A is right")


def test_pairwise_output_rejects_other_dimensions_and_not_evaluable():
    with pytest.raises(ValueError, match="judge_pairwise_output_invalid"):
        validate_pairwise_output(_envelope(1, name="correctness"))
    with pytest.raises(ValueError, match="judge_pairwise_output_invalid"):
        validate_pairwise_output(_envelope(None, status="not_evaluable"))
    with pytest.raises(ValueError, match="Expecting value"):
        validate_pairwise_output("not json")


def test_kernel_validation_accepts_pairwise_envelope():
    materials = {
        "rubric": [{"id": "preference", "evidence_required": False}],
        "evidence": {},
        "unavailable": {},
    }
    assert validate_output(_envelope(3), materials).status == "complete"


def test_pairwise_subject_digest_covers_both_subjects_and_order():
    pairing = {"swapped": False, "config_a": "x", "config_b": "y"}
    base = {"subject_a": {"content": "A"}, "subject_b": {"content": "B"}}
    reversed_ = {"subject_a": {"content": "B"}, "subject_b": {"content": "A"}}
    changed = {**base, "subject_b": {"content": "B2"}}
    digests = {
        pairwise_subject_digest(base, pairing),
        pairwise_subject_digest(reversed_, {**pairing, "swapped": True}),
        pairwise_subject_digest(changed, pairing),
        pairwise_subject_digest(base, {**pairing, "swapped": True}),
    }
    assert len(digests) == 4
    assert pairwise_subject_digest(base, pairing) == pairwise_subject_digest(dict(base), pairing)


def test_pointwise_rubric_serialization_and_digest_are_unchanged():
    rubric = RubricDefinition(judge_config_version=uuid4())
    dumped = rubric.model_dump(mode="json")
    assert "judge_mode" not in dumped
    explicit = RubricDefinition.model_validate({**dumped, "judge_mode": "pointwise"})
    assert explicit.model_dump(mode="json") == dumped
    assert digest(explicit.model_dump(mode="json")) == digest(dumped)
    assert RubricDefinition.model_validate(dumped).judge_mode == "pointwise"
    version = RubricVersion(
        **dumped | {"id": uuid4(), "entity_id": uuid4(), "revision": 1},
        name="r",
        fingerprint="f",
    )
    assert "judge_mode" not in version.model_dump(mode="json")


def test_pairwise_rubric_round_trips():
    rubric = RubricDefinition(judge_config_version=uuid4(), judge_mode="pairwise")
    dumped = rubric.model_dump(mode="json")
    assert dumped["judge_mode"] == "pairwise"
    assert RubricDefinition.model_validate(dumped) == rubric
