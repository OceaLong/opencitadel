"""Judge replay (decision 5): serve a recorded judgement instead of running the Judge.

A Judge cassette is served only for the exact judgement it recorded: the same dataset
case (``case_key``), the byte-identical subject output (``subject_output_digest``)
and the same judge context (``judge_context_digest``: rubric definition incl. its
criteria and scale text, case input and reference, judge configuration and judge
prompt version; database resource ids are excluded). Its final answer is then
re-validated against the current materials. Anything else -- no such recording, an
unparsable or no-longer-valid answer -- is a stale recording (exit 2, re-record),
never a silent score.
"""

import hashlib
from collections.abc import Iterable

from app.domain.evaluation.cassette import JudgeCassette, cassette_digest, judge_subject_digest
from app.domain.evaluation.configuration import digest
from app.domain.evaluation.gate import GateJudgeScore
from app.domain.evaluation.judge_protocol import PROTOCOL, SYSTEM_PROMPT, validate_output


def judge_context_digest(materials: dict, rubric_definition: dict, judge_selection: dict) -> str:
    """Run- and database-independent identity of what the Judge was asked.

    ``rubric_definition`` is the rubric's definition (dimensions with their anchors,
    reference policy, required conditions, judge mode) without its judge
    configuration id; ``judge_selection`` is the judge configuration's selection
    (model, mode, prompt, settings).
    """
    rubric = {
        key: value for key, value in rubric_definition.items() if key != "judge_config_version"
    }
    return digest(
        {
            "protocol": PROTOCOL,
            "prompt": hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
            "trajectory_note": materials.get("trajectory_note"),
            "task": materials.get("task"),
            "reference": materials.get("reference"),
            "rubric": rubric,
            "applicable": materials.get("rubric"),
            "judge": judge_selection,
        }
    )


def recorded_judge_text(cassette: JudgeCassette) -> str | None:
    """The Judge's final answer: the last recorded send that has response content."""
    for entry in sorted(cassette.entries, key=lambda item: item.ordinal, reverse=True):
        if entry.response is not None and isinstance(entry.response.content, str):
            return entry.response.content
    return None


def replay_judgement(
    cassettes: Iterable[JudgeCassette], materials: dict, *, context_digest: str, case_key: str
) -> tuple[GateJudgeScore, ...] | None:
    """Per-dimension scores served from the matching recording; ``None`` when stale."""
    subject = judge_subject_digest(materials.get("subject"))
    matching = sorted(
        (
            cassette
            for cassette in cassettes
            if cassette.subject_output_digest == subject
            and cassette.judge_context_digest == context_digest
            and cassette.case_key == case_key
        ),
        key=cassette_digest,
    )
    for cassette in matching:
        text = recorded_judge_text(cassette)
        if text is None:
            continue
        try:
            output = validate_output(text, materials)
        except ValueError:
            continue
        return tuple(
            GateJudgeScore(
                dimension=dimension.name,
                value=dimension.score,
                status="valid" if dimension.score is not None else "not_evaluable",
            )
            for dimension in output.dimensions
        )
    return None


__all__ = ["judge_context_digest", "recorded_judge_text", "replay_judgement"]
