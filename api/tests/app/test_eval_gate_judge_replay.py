"""Decision 5, end to end on real PostgreSQL: record judgements, serve them in the gate.

A two-case suite is recorded against an in-process provider that answers both the
subjects (the same answer for both cases) and the restricted judge requests. The gate
then replays the bundle with judge thresholds: met -> 0, not met -> 1; a removed
judgement (the other case's identical-output recording never stands in), a changed
rubric text or an unparsable recorded answer -> 2 (stale, re-record).
"""

import asyncio
import json
import shutil

import pytest

from app import eval_gate

JUDGE_PROMPT_HEAD = "Evaluation judge protocol v1."


class _JudgingProvider:
    """Echoes subjects; judges with ``score`` on every dimension that can be scored."""

    def __init__(self, score=3):
        self.score, self.subjects, self.judgements = score, 0, 0

    @staticmethod
    def _reply(payload, content):
        return {
            "model": payload["model"],
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }

    async def complete(self, payload):
        messages = payload["messages"]
        if messages[0]["role"] == "system" and messages[0]["content"].startswith(JUDGE_PROMPT_HEAD):
            self.judgements += 1
            materials = json.loads(messages[1]["content"])
            evidence = sorted(materials["evidence"])
            dimensions = []
            for dimension in materials["rubric"]:
                unavailable = dimension["id"] in materials["unavailable"] or (
                    dimension["evidence_required"] and not evidence
                )
                dimensions.append(
                    {
                        "name": dimension["id"],
                        "score": None if unavailable else self.score,
                        "reason": "deterministic fixture judgement",
                        "evidence": evidence[:1] if dimension["evidence_required"] else [],
                    }
                )
            complete = all(d["score"] is not None for d in dimensions)
            return self._reply(
                payload,
                json.dumps(
                    {
                        "status": "complete" if complete else "not_evaluable",
                        "dimensions": dimensions,
                        "unavailable_reason": None if complete else "fixture: not available",
                    }
                ),
            )
        self.subjects += 1
        # Both cases get the same answer: their judgements still never cross-serve.
        return self._reply(payload, "The amount is 1,284.50 EUR.")


def _thresholds(tmp_path, name, min_mean):
    path = tmp_path / name
    path.write_text(
        "required_rules: [case_0_answer, case_1_answer]\n"
        "rule_pass_rate_min: 1.0\n"
        f"judge:\n  dimension_min_mean: {{correctness: {min_mean}}}\n  max_regression: {{}}\n"
    )
    return path


@pytest.mark.usefixtures("_postgres_available")
def test_decision5_recorded_judgements_drive_judge_thresholds(tmp_path, monkeypatch):
    from app.eval_gate_record import GateCase, Recorder, gate_model
    from tests.app.application.evaluation.test_bundle_roundtrip import _drop_database
    from tests.app.test_builtin_gate_bundle import _fresh, _gate

    cases = tuple(
        GateCase(
            case_key=f"case_{n}",
            input=f"Question number {n}: what is {n} plus {n}?",
            rules=({"kind": "text_exact", "id": f"case_{n}_answer"},),
        )
        for n in range(2)
    )
    name, settings = _fresh(monkeypatch)
    provider = _JudgingProvider(score=3)
    bundle = tmp_path / "bundle"

    async def record():
        async with eval_gate.open_gate(
            settings,
            [gate_model()],
            user_id=eval_gate.GATE_USER_ID,
            keep_payloads=True,
            require_new_user=True,
        ) as runtime:
            await Recorder(
                runtime,
                provider,
                cases=cases,
                expected_failures=frozenset(),
                pending_cases=(),
                judge=True,
            ).run(bundle)

    try:
        asyncio.run(record())
    finally:
        _drop_database(name)
    assert provider.judgements == 2
    manifest = json.loads((bundle / "bundle.json").read_text())
    assert len(manifest["judge_cassettes"]) == 2
    judged = [json.loads((bundle / e["path"]).read_text()) for e in manifest["judge_cassettes"]]
    # Identical subject outputs, one recording per case, each bound to its context.
    assert len({c["subject_output_digest"] for c in judged}) == 1
    assert sorted(c["case_key"] for c in judged) == ["case_0", "case_1"]
    assert all(len(c["judge_context_digest"]) == 64 for c in judged)

    code, summary = _gate(tmp_path, monkeypatch, bundle, _thresholds(tmp_path, "met.yaml", 3))
    assert code == 0, summary
    assert "| `correctness` | 3.000 | 3.000 |" in summary
    assert "provider calls: 0" in summary
    code, summary = _gate(tmp_path, monkeypatch, bundle, _thresholds(tmp_path, "unmet.yaml", 3.5))
    assert code == 1, summary
    assert "judge correctness mean 3.000 < 3.500" in summary

    # Drop case_1's recording: case_0's (same subject output) must not stand in.
    stale = tmp_path / "stale"
    shutil.copytree(bundle, stale)
    kept = [
        e
        for e, c in zip(manifest["judge_cassettes"], judged, strict=True)
        if c["case_key"] == "case_0"
    ]
    for entry in manifest["judge_cassettes"]:
        if entry not in kept:
            (stale / entry["path"]).unlink()  # the importer refuses unreferenced objects
    (stale / "bundle.json").write_text(json.dumps({**manifest, "judge_cassettes": kept}))
    code, summary = _gate(tmp_path, monkeypatch, stale, _thresholds(tmp_path, "stale.yaml", 3))
    assert code == 2, summary
    assert summary.count("reason `judge_recording_missing`") == 1

    # A changed rubric criterion text: the recordings no longer fit their context.
    from app.domain.evaluation.configuration import digest
    from app.domain.evaluation.rubric import RubricDefinition

    edited = tmp_path / "rubric-edited"
    shutil.copytree(bundle, edited)
    definition = json.loads(json.dumps(manifest["rubric"]["definition"]))
    definition["dimensions"][0]["anchors"][0] += " (stricter)"
    rubric = {
        **manifest["rubric"],
        "definition": definition,
        "fingerprint": digest(RubricDefinition.model_validate(definition).model_dump(mode="json")),
    }
    (edited / "bundle.json").write_text(json.dumps({**manifest, "rubric": rubric}))
    code, summary = _gate(tmp_path, monkeypatch, edited, _thresholds(tmp_path, "edited.yaml", 3))
    assert code == 2, summary
    assert summary.count("reason `judge_recording_missing`") == 2
