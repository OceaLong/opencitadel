from uuid import uuid4

from app.domain.evaluation.configuration import digest
from app.domain.evaluation.rubric import RubricDefinition, RubricDimension, default_dimensions


def test_default_dimensions_include_process_efficiency_and_tool_appropriateness():
    by_id = {d.id: d for d in default_dimensions()}
    for key in ("process_efficiency", "tool_appropriateness"):
        assert by_id[key].evidence == "trajectory"
        assert len(by_id[key].anchors) == 5
        assert all(by_id[key].anchors)
    assert [d.evidence for d in default_dimensions()[:3]] == ["output"] * 3


def test_output_dimension_serialization_and_digest_are_unchanged():
    anchors = tuple(f"anchor {i}" for i in range(5))
    dimension = RubricDimension(id="a", name="A", anchors=anchors)
    dumped = dimension.model_dump(mode="json")
    assert "evidence" not in dumped
    legacy = {"id": "a", "name": "A", "anchors": list(anchors), "evidence_required": False}
    assert dumped == legacy
    assert digest(dumped) == digest(legacy)
    assert RubricDimension.model_validate(legacy) == dimension


def test_trajectory_evidence_round_trips():
    dimension = default_dimensions()[3]
    dumped = dimension.model_dump(mode="json")
    assert dumped["evidence"] == "trajectory"
    assert RubricDimension.model_validate(dumped) == dimension


def test_stored_three_dimension_rubric_keeps_its_dimensions():
    stored = RubricDefinition(
        judge_config_version=uuid4(), dimensions=default_dimensions()[:3]
    ).model_dump(mode="json")
    assert RubricDefinition.model_validate(stored).model_dump(mode="json") == stored
    assert len(stored["dimensions"]) == 3
