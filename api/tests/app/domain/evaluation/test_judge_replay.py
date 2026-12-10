"""Decision 5: recorded judgements are served only for the exact judgement they recorded."""

import json
from uuid import uuid4

from app.domain.evaluation.cassette import (
    CassetteEntry,
    CassetteResponse,
    JudgeCassette,
    judge_subject_digest,
)
from app.domain.evaluation.judge_replay import (
    judge_context_digest,
    recorded_judge_text,
    replay_judgement,
)

MATERIALS = {
    "task": "What is the amount?",
    "subject": "The amount is 1,284.50 EUR.",
    "reference": None,
    "rubric": [
        {"id": "correctness", "evidence_required": False},
        {"id": "completeness", "evidence_required": False},
    ],
    "evidence": {},
    "unavailable": {},
    "resources": [],
    "recording": None,
}


def _answer(scores):
    return json.dumps(
        {
            "status": "complete",
            "dimensions": [
                {"name": name, "score": score, "reason": "recorded", "evidence": []}
                for name, score in scores.items()
            ],
            "unavailable_reason": None,
        }
    )


RUBRIC = {"dimensions": [{"id": "correctness", "anchors": ["0", "1", "2", "3", "4"]}]}
JUDGE = {"model_id": "judge", "mode": "ask", "purpose": "evaluation_judge"}
CONTEXT = judge_context_digest(MATERIALS, RUBRIC, JUDGE)


def _serve(cassettes, materials=MATERIALS, *, context=CONTEXT, case_key="case_0"):
    return replay_judgement(cassettes, materials, context_digest=context, case_key=case_key)


def _cassette(*contents, subject=MATERIALS["subject"], context=CONTEXT, case_key="case_0"):
    return JudgeCassette(
        run_id=uuid4(),
        entries=tuple(
            CassetteEntry(
                ordinal=index,
                logical_identity="model:0",
                attempt=index,
                fallback_ordinal=0,
                native_payload_digest=f"{index:064x}",
                provider="openai",
                request_model="judge",
                response=CassetteResponse(content=content, finish_reason="stop"),
            )
            for index, content in enumerate(contents)
        ),
        subject_output_digest=judge_subject_digest(subject),
        judge_context_digest=context,
        case_key=case_key,
    )


def test_final_recorded_answer_is_served_per_dimension():
    recording = _cassette("{invalid", _answer({"correctness": 4, "completeness": 3}))
    assert recorded_judge_text(recording).startswith("{")
    scores = _serve([recording])
    assert [(s.dimension, s.value, s.status) for s in scores] == [
        ("correctness", 4, "valid"),
        ("completeness", 3, "valid"),
    ]


def test_another_subject_output_is_stale():
    recording = _cassette(_answer({"correctness": 4, "completeness": 3}), subject="other")
    assert _serve([recording]) is None
    assert _serve([]) is None


def test_changed_rubric_is_stale_not_an_error():
    recording = _cassette(_answer({"correctness": 4}))
    assert _serve([recording]) is None


def test_unparsable_recorded_judge_output_is_stale():
    assert _serve([_cassette("{not json")]) is None


def test_another_case_with_the_same_subject_output_never_stands_in():
    recording = _cassette(_answer({"correctness": 4, "completeness": 3}), case_key="case_1")
    assert _serve([recording]) is None
    assert _serve([recording], case_key="case_1") is not None


def test_changed_judge_context_is_stale():
    recording = _cassette(_answer({"correctness": 4, "completeness": 3}))
    changed_rubric = {"dimensions": [{"id": "correctness", "anchors": ["0", "1", "2", "3", "4!"]}]}
    for context in (
        judge_context_digest(MATERIALS, changed_rubric, JUDGE),
        judge_context_digest(MATERIALS, RUBRIC, {**JUDGE, "model_id": "other"}),
        judge_context_digest({**MATERIALS, "reference": "new"}, RUBRIC, JUDGE),
    ):
        assert context != CONTEXT
        assert _serve([recording], context=context) is None
    # Database resource ids are not part of the context.
    assert judge_context_digest({**MATERIALS, "resources": [{"id": "x"}]}, RUBRIC, JUDGE) == CONTEXT
    # Old recordings (no context) are never served.
    unbound = JudgeCassette.model_validate(
        recording.model_dump() | {"judge_context_digest": None, "case_key": None}
    )
    assert "judge_context_digest" not in unbound.model_dump()
    assert _serve([unbound]) is None


def test_not_evaluable_dimension_is_kept():
    answer = json.dumps(
        {
            "status": "not_evaluable",
            "dimensions": [
                {"name": "correctness", "score": 4, "reason": "ok", "evidence": []},
                {"name": "completeness", "score": None, "reason": "n/a", "evidence": []},
            ],
            "unavailable_reason": "partial",
        }
    )
    scores = _serve([_cassette(answer)])
    assert [(s.dimension, s.status) for s in scores] == [
        ("correctness", "valid"),
        ("completeness", "not_evaluable"),
    ]
